"""Optional local counters for compact CLI results. No catalog or conversation data."""
from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from .agent_read import MAX_RESPONSE_BYTES
from .entity_evidence import TOPICS
from .user_config import user_index_path


OPERATIONS = {"find-projects", "project-summary", "find-runs"} | {f"entity-evidence.{t}" for t in TOPICS}
# Approximate ratio for compact JSON on the synthetic agent benchmark.
BYTES_PER_TOKEN = 3.5
_HEADER = b'{"dlite_agent_usage":1}\n'


def _directory(config_dir: Path | None) -> Path:
    return user_index_path(config_dir).parent / "agent-usage"


def _enabled(directory: Path) -> bool:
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


def record_read(config_dir: Path | None, operation: str, size: int, elapsed_us: int) -> None:
    """Accept only the operation label and numbers, never the result or arguments."""
    directory = _directory(config_dir)
    if operation not in OPERATIONS or not _enabled(directory):
        return
    event = {"utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "operation": operation, "bytes": size, "elapsed_us": elapsed_us}
    line = (json.dumps(event, separators=(",", ":")) + "\n").encode("ascii")
    with _events(directory, append=True) as log:
        if log.write(line) != len(line):
            raise OSError("Incomplete usage record.")


def usage_report(config_dir: Path | None, *, enable: bool | None = None) -> dict:
    """Return aggregate sizes, estimates and handler time for successful compact reads."""
    directory = _directory(config_dir)
    marker = directory / "enabled"
    path = directory / "events.jsonl"
    enabled = _enabled(directory)
    if enable is False and enabled:
        marker.unlink()
        enabled = False
    if enable:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    totals = {"calls": 0, "bytes": 0, "elapsed_us": 0}
    operations = {}
    skipped = 0
    if enable or enabled or path.exists():
        with _events(directory, create=bool(enable)) as log:
            for line in log:
                try:
                    event = json.loads(line)
                    op, size, elapsed = event["operation"], event["bytes"], event["elapsed_us"]
                    if (op not in OPERATIONS or type(size) is not int or not 0 < size <= MAX_RESPONSE_BYTES + 1
                            or type(elapsed) is not int or elapsed < 0):
                        raise ValueError
                except (ValueError, KeyError, TypeError):
                    skipped += 1
                    continue
                bucket = operations.setdefault(op, {"calls": 0, "bytes": 0, "elapsed_us": 0})
                for counts in (bucket, totals):
                    counts["calls"] += 1
                    counts["bytes"] += size
                    counts["elapsed_us"] += elapsed
    if enable and not enabled:
        marker.touch(mode=0o600, exist_ok=False)
        enabled = True
    for counts in (totals, *operations.values()):
        counts["estimated_response_tokens"] = round(counts["bytes"] / BYTES_PER_TOKEN)
    return {"enabled": enabled, "bytes_per_token": BYTES_PER_TOKEN,
            "total": totals, "operations": operations, "skipped": skipped}
