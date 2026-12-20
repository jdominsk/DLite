"""Optional local counters for compact CLI results. No catalog or conversation data."""
from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO

from .agent_read import MAX_RESPONSE_BYTES
from .entity_evidence import TOPICS
from .user_config import user_index_path


OPERATIONS = {"find-projects", "project-summary", "find-runs"} | {f"entity-evidence.{t}" for t in TOPICS}
# Approximate ratio for compact JSON on the synthetic agent benchmark.
BYTES_PER_TOKEN = 3.5
PERIOD_DAYS = (1, 7, 30)
_HEADER = b'{"dlite_agent_usage":1}\n'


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
    """Change the local preference without scanning or deleting prior measurements."""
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
        marker.unlink()


def record_read(config_dir: Path | None, operation: str, size: int, elapsed_us: int) -> None:
    """Accept only the operation label and numbers, never the result or arguments."""
    if operation not in OPERATIONS or not usage_enabled(config_dir):
        return
    event = {"utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "operation": operation, "bytes": size, "elapsed_us": elapsed_us}
    line = (json.dumps(event, separators=(",", ":")) + "\n").encode("ascii")
    with _events(_directory(config_dir), append=True) as log:
        if log.write(line) != len(line):
            raise OSError("Incomplete usage record.")


def _counts() -> dict[str, int]:
    return {"calls": 0, "bytes": 0, "elapsed_us": 0}


def _local_day(stamp: str) -> date:
    if not isinstance(stamp, str):
        raise ValueError("Missing usage timestamp.")
    recorded = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if recorded.tzinfo is None:
        raise ValueError("Expected a timestamp with a UTC offset.")
    # Convert each instant separately so changes in daylight saving time are respected.
    return recorded.astimezone().date()


def usage_report(config_dir: Path | None, *, enable: bool | None = None, include_daily: bool = False) -> dict:
    """Compute all-time usage and optional local calendar windows in one pass."""
    if enable is not None:
        set_usage_enabled(config_dir, enable)
    directory = _directory(config_dir)
    enabled = usage_enabled(config_dir)
    totals = _counts()
    operations = {}
    daily = {}
    if include_daily:
        today = date.today()
        daily = {today - timedelta(days=i): _counts() for i in reversed(range(max(PERIOD_DAYS)))}
    skipped = 0
    if enabled or (directory / "events.jsonl").exists():
        with _events(directory) as log:
            for line in log:
                try:
                    event = json.loads(line)
                    op, size, elapsed = event["operation"], event["bytes"], event["elapsed_us"]
                    if (op not in OPERATIONS or type(size) is not int or not 0 < size <= MAX_RESPONSE_BYTES + 1
                            or type(elapsed) is not int or elapsed < 0):
                        raise ValueError
                    # Use the same validity rules for lifetime and dated reports.
                    day = daily.get(_local_day(event["utc"]))
                except (ValueError, KeyError, TypeError, OverflowError, OSError):
                    skipped += 1
                    continue
                if op not in operations:
                    operations[op] = _counts()
                for counts in (operations[op], totals, day):
                    if counts is None:
                        continue
                    counts["calls"] += 1
                    counts["bytes"] += size
                    counts["elapsed_us"] += elapsed
    report = {"enabled": enabled, "bytes_per_token": BYTES_PER_TOKEN,
              "total": totals, "operations": operations, "skipped": skipped}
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
