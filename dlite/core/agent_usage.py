"""Opt-in CLI operation and output counters. No arguments, paths or response content."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from typing import BinaryIO

from .agent_read import MAX_RESPONSE_BYTES
from .entity_evidence import TOPICS
from .user_config import user_index_path


COMPACT = {"find-projects", "project-summary", "find-runs", "recent-runs"} | {f"entity-evidence.{t}" for t in TOPICS}
FULL_READS = {
    "report", "list", "project-status", "project-coverage", "list-projects", "resolve-project",
    "validate-packet", "literature-reviews", "literature-find", "literature-duplicates",
}
WRITES = {
    "init", "import-packet", "sync-packet", "create-pool-packet", "import-project-registry",
    "import-folder-inventory", "import-figure-audits", "refresh-project", "register-project",
    "literature-import", "literature-add-paper",
}
OPERATIONS = COMPACT | FULL_READS | WRITES
# Approximate ratio for compact JSON on the synthetic agent benchmark.
BYTES_PER_TOKEN = 3.5
PERIOD_DAYS = (1, 7, 30)
_HEADER = b'{"dlite_agent_usage":1}\n'
_TEMP_ROOT = Path("/tmp")
_BATCH_SIZE = 512


def _directory(config_dir: Path | None) -> Path:
    return user_index_path(config_dir).parent / "agent-usage"


def usage_enabled(config_dir: Path | None) -> bool:
    """Read the switch without opening the event history or any catalog."""
    directory = _directory(config_dir)
    try:
        info = (directory / "enabled").lstat()
    except FileNotFoundError:
        return False
    if (directory.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_size != 0):
        raise ValueError("Invalid usage marker.")
    return True


@contextmanager
def _events(directory: Path, *, create: bool = False, append: bool = False) -> Iterator[BinaryIO]:
    """Append one small line at a time. Reject unrelated files and links."""
    if directory.is_symlink():
        raise ValueError("Expected a local usage directory.")
    path = directory / "events.jsonl"
    if create:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as log:
                log.write(_HEADER)
    flags = os.O_RDWR | os.O_APPEND if append else os.O_RDONLY
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "r+b" if append else "rb", buffering=0 if append else -1) as log:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or log.read(len(_HEADER)) != _HEADER:
            raise ValueError("Invalid usage log.")
        yield log


def set_usage_enabled(config_dir: Path | None, enabled: bool) -> None:
    """Change the local preference without deleting prior measurements."""
    if type(enabled) is not bool:
        raise ValueError("Expected a boolean usage preference.")
    directory = _directory(config_dir)
    marker = directory / "enabled"
    current = usage_enabled(config_dir)
    if enabled:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with _events(directory, create=True):
            if not current:
                marker.touch(mode=0o600, exist_ok=False)
    elif current:
        collect_pending(config_dir)
        marker.unlink()


def _append(log: BinaryIO, event: dict) -> None:
    line = (json.dumps(event, separators=(",", ":")) + "\n").encode("ascii")
    if log.write(line) != len(line):
        raise OSError("Incomplete usage record.")


def _inbox(directory: Path, *, create: bool = False) -> Path:
    """Use the same private OS temp directory for the app and sandboxed CLI."""
    key = hashlib.blake2s(os.fsencode(directory.resolve()), digest_size=12).hexdigest()
    path = _TEMP_ROOT / f"dlite-usage-{os.getuid()}-{key}"
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Invalid usage inbox.")
    return path


def _enqueue(directory: Path, event: dict) -> None:
    inbox = _inbox(directory, create=True)
    path = inbox / secrets.token_hex(16)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as receipt:
        _append(receipt, event)
    path.replace(path.with_suffix(".json"))


def _receipt(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as receipt:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or info.st_nlink != 1 or info.st_size > 256):
            raise ValueError("Invalid receipt.")
        event = json.loads(receipt.read(257))
    if not isinstance(event, dict) or set(event) != {"operation", "utc", "bytes", "elapsed_us"}:
        raise ValueError("Unexpected receipt fields.")
    event["utc"] = _validate_event(event).astimezone(timezone.utc).isoformat(timespec="seconds")
    return event


def _seen_receipts(directory: Path, pending: dict[str, Path]) -> set[str]:
    """Recover safely after an append succeeded but removal of the receipt failed."""
    seen = set()
    with _events(directory) as history:
        for line in history:
            if b'"receipt"' in line:
                try:
                    key = json.loads(line)["receipt"]
                    if key in pending:
                        seen.add(key)
                except (KeyError, TypeError, ValueError):
                    continue
    return seen


def collect_pending(config_dir: Path | None = None) -> int:
    """Import a bounded set of timestamped receipts. A read-only client leaves them for the app."""
    if os.name != "posix":
        return 0
    import fcntl

    directory = _directory(config_dir)
    collected = 0
    try:
        if not usage_enabled(config_dir):
            return 0
        with os.scandir(_inbox(directory)) as files:
            pending = {item.name[:-5]: Path(item.path) for item in islice(files, _BATCH_SIZE)
                       if re.fullmatch(r"[0-9a-f]{32}\.json", item.name)}
        if not pending:
            return 0
        with _events(directory, append=True) as log:
            fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen = _seen_receipts(directory, pending)
            for key, path in pending.items():
                try:
                    event = _receipt(path)
                    if key not in seen:
                        _append(log, {**event, "receipt": key})
                        collected += 1
                    path.unlink()
                except (OSError, TypeError, ValueError, OverflowError):
                    continue
    except (OSError, ValueError):
        pass  # No inbox, a concurrent collector, or a read-only config.
    return collected


def record_read(config_dir: Path | None, operation: str, size: int, elapsed_us: int) -> None:
    """Accept only the operation label and numbers, never the result or arguments."""
    if operation not in OPERATIONS or not usage_enabled(config_dir):
        return
    event = {"utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "operation": operation, "bytes": size, "elapsed_us": elapsed_us}
    _validate_event(event)
    directory = _directory(config_dir)
    try:
        with _events(directory, append=True) as log:
            _append(log, event)
    except OSError as error:
        if os.name != "posix" or not (isinstance(error, PermissionError) or error.errno == errno.EROFS):
            raise
        with _events(directory):  # Only queue for a readable, valid DLite history.
            _enqueue(directory, event)


def _counts() -> dict[str, int]:
    return {"calls": 0, "writes": 0, "bytes": 0, "elapsed_us": 0}


def _timestamp(stamp: str) -> datetime:
    if not isinstance(stamp, str):
        raise ValueError("Missing usage timestamp.")
    recorded = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if recorded.tzinfo is None:
        raise ValueError("Expected a timestamp with a UTC offset.")
    return recorded


def _validate_event(event: dict) -> datetime:
    op, size, elapsed = event["operation"], event["bytes"], event["elapsed_us"]
    limit = MAX_RESPONSE_BYTES + 1 if op in COMPACT else 2**40
    if (op not in OPERATIONS or type(size) is not int or not 0 <= size <= limit
            or (op in COMPACT and size == 0) or type(elapsed) is not int or not 0 <= elapsed < 2**48):
        raise ValueError("Invalid usage measurement.")
    return _timestamp(event["utc"])


def usage_report(config_dir: Path | None, *, enable: bool | None = None, include_daily: bool = False,
                 since: str | None = None) -> dict:
    """Compute all-time usage and optional local calendar windows in one pass."""
    if enable is not None:
        set_usage_enabled(config_dir, enable)
    directory = _directory(config_dir)
    enabled = usage_enabled(config_dir)
    if enabled:
        collect_pending(config_dir)
    start = _timestamp(since) if since is not None else None
    since_bytes = {str(n): 0 for n in (0, *PERIOD_DAYS)}
    totals = _counts()
    operations = {}
    daily = {}
    today = date.today()
    if include_daily:
        daily = {today - timedelta(days=i): _counts() for i in reversed(range(max(PERIOD_DAYS)))}
    skipped = 0
    if enabled or (directory / "events.jsonl").exists():
        with _events(directory) as log:
            for line in log:
                try:
                    event = json.loads(line)
                    instant = _validate_event(event)
                    op, size, elapsed = event["operation"], event["bytes"], event["elapsed_us"]
                    # Convert each instant separately to respect local daylight saving transitions.
                    local_date = instant.astimezone().date()
                    day = daily.get(local_date)
                except (ValueError, KeyError, TypeError, OverflowError, OSError):
                    skipped += 1
                    continue
                if op not in operations:
                    operations[op] = _counts()
                if start is not None and instant >= start:
                    since_bytes["0"] += size
                    for n in PERIOD_DAYS:
                        if 0 <= (today - local_date).days < n:
                            since_bytes[str(n)] += size
                for counts in (operations[op], totals, day):
                    if counts is None:
                        continue
                    counts["writes" if op in WRITES else "calls"] += 1
                    counts["bytes"] += size
                    counts["elapsed_us"] += elapsed
    report = {"enabled": enabled, "bytes_per_token": BYTES_PER_TOKEN,
              "total": totals, "operations": operations, "skipped": skipped}
    if start is not None:
        report["since_bytes"] = since_bytes
    periods = {}
    if include_daily:
        rows = list(daily.values())
        # Sum bytes before rounding, just as for the all-time total.
        periods = {str(n): {key: sum(row[key] for row in rows[-n:]) for key in totals} for n in PERIOD_DAYS}
        report["periods"] = periods
    for counts in (totals, *operations.values(), *daily.values(), *periods.values()):
        counts["estimated_response_tokens"] = round(counts["bytes"] / BYTES_PER_TOKEN)
    if include_daily:
        report["daily"] = [{"date": day.isoformat(), **counts} for day, counts in daily.items()]
    return report
