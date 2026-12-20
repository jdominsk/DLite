from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from .packet import import_packet
from .repository import LiteRepository


class PacketSyncError(RuntimeError):
    """Raised when a remote sidecar packet cannot be copied."""


class PacketValidationError(RuntimeError):
    """Raised when a packet or its destination references are invalid."""


def is_remote_packet_spec(packet: str) -> bool:
    """Return True for scp-style remote packet specs.

    Datamak Lite intentionally starts with the simple transport that is already
    used in the project workflow:

    ``user@host:/absolute/path/datamak_lite.json``

    Local absolute paths such as ``/tmp/datamak_lite.json`` return False.
    """

    if "://" in packet:
        return False
    if packet.startswith("/"):
        return False
    if ":" not in packet:
        return False
    host, remote_path = packet.split(":", 1)
    return bool(host and remote_path.startswith("/"))


def cached_packet_path(remote_packet: str, cache_dir: str | Path) -> Path:
    digest = hashlib.sha256(remote_packet.encode("utf-8")).hexdigest()[:12]
    basename = Path(remote_packet.rsplit(":", 1)[-1]).name or "datamak_lite.json"
    if not basename.endswith(".json"):
        basename = f"{basename}.json"
    return Path(cache_dir).expanduser().resolve() / f"{Path(basename).stem}_{digest}.json"


def planned_packet_path(db: str | Path, packet: str, cache_dir: str | Path | None = None) -> Path:
    """Resolve a dry run without opening the database or creating the cache."""
    if not is_remote_packet_spec(packet):
        return Path(packet).expanduser()
    return cached_packet_path(packet, cache_dir if cache_dir is not None else Path(db).parent / "packets")


def sync_packet_to_cache(
    remote_packet: str,
    cache_dir: str | Path,
    *,
    dry_run: bool = False,
    timeout_seconds: int = 60,
) -> Path:
    """Copy a remote packet into a local cache with scp and return its path."""

    destination = cached_packet_path(remote_packet, cache_dir)
    if dry_run:
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "scp",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={min(timeout_seconds, 20)}",
        remote_packet,
        str(destination),
    ]
    try:
        subprocess.run(command, check=True, timeout=timeout_seconds, text=True, capture_output=True)
    except subprocess.TimeoutExpired as exc:
        raise PacketSyncError(f"SCP timed out after {timeout_seconds} s while copying {remote_packet}") from exc
    except subprocess.CalledProcessError as exc:
        message = (exc.stderr or exc.stdout or str(exc)).strip()
        raise PacketSyncError(f"SCP failed while copying {remote_packet}: {message}") from exc
    return destination


def sync_and_import_packet(
    repo: LiteRepository,
    packet: str,
    *,
    cache_dir: str | Path | None = None,
    dry_run: bool = False,
    timeout_seconds: int = 60,
) -> tuple[str | None, Path]:
    """Import a local packet, or first sync a remote packet into a local cache.

    Returns ``(root_uid, local_packet_path)``.  In dry-run mode no import is
    performed and ``root_uid`` is ``None``.
    """

    destination = planned_packet_path(repo.db_path, packet, cache_dir)
    if dry_run:
        return None, destination
    try:
        if not is_remote_packet_spec(packet):
            return import_packet(repo, destination), destination

        # A failed transfer or rejected import must leave the last valid cache intact.
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
            candidate = sync_packet_to_cache(packet, staging, timeout_seconds=timeout_seconds)
            root_uid = import_packet(repo, candidate, remote=True)
            try:
                candidate.replace(destination)
            except OSError as exc:
                raise PacketSyncError(f"Imported {root_uid!r} but could not publish cache {destination}: {exc}") from exc
            return root_uid, destination
    except (ValueError, sqlite3.IntegrityError) as exc:
        raise PacketValidationError(f"Invalid Datamak Lite packet: {exc}") from exc
    except OSError as exc:
        raise PacketSyncError(f"Cannot read or stage packet {packet}: {exc}") from exc
