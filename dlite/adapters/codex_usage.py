"""Opt-in local Codex counters. Never open rollouts or select message fields."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

from dlite.core.user_config import user_index_path


def _ledger_path(config_dir: Path | None) -> Path:
    # Personal even if a project or its registry is on shared storage.
    key = hashlib.blake2s(os.fsencode(user_index_path(config_dir).resolve()), digest_size=12).hexdigest()
    return Path.home() / "Library/Application Support/DLite/Usage" / f"{key}.sqlite"


def _read_counters() -> dict[bytes, int]:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    candidates = {int(path.stem[6:]): path for path in home.glob("state_*.sqlite")
                  if path.stem[6:].isdigit() and path.is_file() and not path.is_symlink()}
    if not candidates:
        raise ValueError("Local Codex token counters are unavailable.")
    path = candidates[max(candidates)]
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        rows = db.execute("SELECT id, tokens_used FROM threads WHERE tokens_used >= 0")
        return {hashlib.blake2s(uid.encode(), digest_size=16).digest(): tokens
                for uid, tokens in rows if isinstance(uid, str) and type(tokens) is int}


def _sample(db: sqlite3.Connection, now: datetime, current: dict[bytes, int], baseline: bool) -> None:
    previous = dict(db.execute("SELECT key, tokens FROM counters")) if not baseline else {}
    if baseline:
        db.execute("DELETE FROM counters")
        db.execute("INSERT OR REPLACE INTO setting VALUES (1, ?)", (now.isoformat(timespec="seconds"),))
    last = db.execute("SELECT since FROM setting WHERE id=1").fetchone()[0]
    delta = 0
    changes = []
    for key, value in current.items():
        before = previous.get(key)
        if before == value:
            continue
        # A new or initially empty thread may inherit a parent's lifetime
        # total. Only count growth after the first positive sample.
        if before:
            delta += max(0, value - before)
        changes.append((key, value))
    db.executemany("INSERT OR REPLACE INTO counters VALUES (?,?)", changes)
    if delta:
        db.execute("""INSERT INTO daily VALUES (?,?,?) ON CONFLICT(day, since)
                      DO UPDATE SET tokens=tokens+excluded.tokens""",
                   (now.astimezone().date().isoformat(), last, delta))


def _totals(db: sqlite3.Connection, now: datetime, since: str | None) -> dict:
    today = now.astimezone().date()
    periods = {str(days): 0 for days in (1, 7, 30, 0)}
    current = periods.copy()
    for day, epoch, value in db.execute("SELECT day, since, tokens FROM daily"):
        age = (today - date.fromisoformat(day)).days
        for window in periods:
            if window == "0" or 0 <= age < int(window):
                periods[window] += value
                if since == epoch:
                    current[window] += value
    return {"periods": periods, "comparison": current}


def codex_usage(config_dir: Path | None, *, enable: bool | None = None,
                now: datetime | None = None, sample_only: bool = False) -> dict:
    """Record positive counter changes on the local observation day, never backfill."""
    if enable is not None and type(enable) is not bool:
        raise ValueError("Invalid Codex counter preference.")
    now = now or datetime.now(timezone.utc)
    path = _ledger_path(config_dir)
    if path.is_symlink():
        raise ValueError("Invalid local usage file.")
    if not path.exists():
        if not enable:
            return {"enabled": False}
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        path.touch(mode=0o600, exist_ok=False)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Expected a private Codex counter file.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS setting(id INTEGER PRIMARY KEY, since TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS counters(key BLOB PRIMARY KEY, tokens INTEGER)")
        db.execute("CREATE TABLE IF NOT EXISTS daily(day TEXT, since TEXT, tokens INTEGER, PRIMARY KEY(day,since))")
        row = db.execute("SELECT since FROM setting WHERE id=1").fetchone()
        if enable is False:
            db.execute("DELETE FROM setting")
            db.execute("DELETE FROM counters")
            row = None
        message = None
        if row or enable:
            try:
                current = _read_counters()
            except (OSError, ValueError, sqlite3.Error):
                if enable is True:
                    raise ValueError("Cannot read the local Codex token counters.") from None
                message = "Codex counters unavailable. Showing the last recorded totals."
            else:
                # A failed ledger write must roll back the baseline and daily totals together.
                _sample(db, now, current, baseline=row is None)
        row = db.execute("SELECT since FROM setting WHERE id=1").fetchone()
        since = row[0] if row else None
        result = {"enabled": bool(row), "since": since, "message": message}
        if not sample_only:
            result.update(_totals(db, now, since))
        return result
