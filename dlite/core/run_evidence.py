"""Shared interpretation of recorded simulation activity and archive evidence."""
from __future__ import annotations

import json
import posixpath
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import unquote, urlsplit

from .hpc_sites import MACHINE_NAMES, catalog_machine_id, machine_id, path_machine
from .project_metadata import STATUS_SYNC_OBSERVATION, observation, record, utc_stamp


RUN_TYPES = {"run", "simulation", "simulation_segment"}
POOL_TYPES = {"pool", "simulation_pool"}
LOCAL_PATH_PREFIXES = ("/Users/", "/private/", "/tmp/")
RUN_STATES = {
    "running": {"running", "running_from_pbs", "r"},
    "pending": {"pending", "queued", "queued_from_pbs", "submitted", "submitted_pending",
                "torun", "restart", "wait", "waiting", "pd", "q"},
    "completed": {"success", "complete", "completed", "finished", "converged", "done"},
    "attention": {"error", "failed", "crashed", "interrupted", "stopped_walltime_limit",
                  "crashed_partial_output", "timeout", "cancelled", "canceled", "hold",
                  "started_then_stopped_before_f3d", "walltime_stopped_medium_debug_variant",
                  "walltime_stopped_xgca_outputs_present", "restart_available_output_missing"},
}
_STATE_BY_LABEL = {label: state for state, labels in RUN_STATES.items() for label in labels}
QUEUED_STATUSES = {"queued", "queued_from_pbs", "submitted", "submitted_pending", "pd", "q"}
STATUS_DISPOSITIONS = {
    "accepted_failure": "accepted_failure", "failure_accepted": "accepted_failure",
    "put_aside": "put_aside", "set_aside": "put_aside",
}
FOLLOW_UP_AFTER = timedelta(days=1)
GX_FINGERPRINT_METHOD = "recursive_path_size_mtime_ns_symlink_sha256_v1"


def object_json(value: str) -> dict[str, Any]:
    try:
        payload = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def run_state(status: str) -> str:
    return _STATE_BY_LABEL.get(status.strip().lower(), "other")


def attempt_id(metadata: dict) -> str | None:
    value = metadata.get("attempt_id")
    if type(value) in (str, int):
        return str(value).strip() or None
    return None


def matches_attempt(metadata: dict, evidence: dict) -> bool:
    attempt = attempt_id(metadata)
    other = evidence.get("attempt_id", evidence.get("attempt"))
    return not (attempt and other and attempt != str(other))


def current_attempt_metadata(metadata: dict) -> dict:
    """Ignore an earlier attempt's sync for display and review, without editing the saved evidence."""
    sync = metadata.get(STATUS_SYNC_OBSERVATION)
    if isinstance(sync, dict) and not matches_attempt(metadata, sync):
        return {k: v for k, v in metadata.items() if k != STATUS_SYNC_OBSERVATION}
    return metadata


def run_presentation(status: str, metadata: dict[str, Any]) -> tuple[str, str | None]:
    """Group explicit review decisions separately from operational status."""
    state = run_state(status)
    value = metadata.get("status_disposition", status)
    if not isinstance(value, str):
        return state, None
    disposition = STATUS_DISPOSITIONS.get(re.sub(r"[\s_-]+", "_", value.strip().casefold()))
    review = record(metadata.get("status_review"))
    active = has_recorded_activity(status, metadata)
    if review and "status_disposition" in metadata:
        metadata = current_attempt_metadata(metadata)
        reviewed_at = utc_stamp(review.get("reviewed_at"))
        observed_at = observation(metadata, status=status)
        # Old reviews retained just the displayed job, which could be a last-job hint.
        # Only a positive current identity can establish a replacement.
        reviewed_job = _first_job_id(review.get("current_job_id", review.get("job_id")))
        current = current_job_id(metadata, status)
        if (review.get("status") != status or (current is not None and current != reviewed_job)
                or not reviewed_at or (active and observed_at and observed_at >= reviewed_at)):
            return state, None
    elif active:
        return state, None
    return ("completed", disposition) if disposition else (state, None)


def has_recorded_activity(status: str, metadata: dict[str, Any]) -> bool:
    scheduler = record(metadata.get(STATUS_SYNC_OBSERVATION))
    return (run_state(status) == "running" or status.strip().casefold() in QUEUED_STATUSES
            or (run_state(status) == "pending" and scheduler.get("local_status") == status
                and scheduler.get("job_state") in ("PENDING", "Q", "W") and matches_attempt(metadata, scheduler)))


def stale_activity(
    row: sqlite3.Row, metadata: dict[str, Any], now: datetime, *, jobs: bool = False,
    observed_at: str | None = None,
) -> bool:
    status = row["status"]
    observed = observed_at or observation(current_attempt_metadata(metadata), status=status)
    return bool((entity_location(row, metadata)[0] or observed or jobs)
                and has_recorded_activity(status, metadata)
                and (observed is None or datetime.fromisoformat(observed.replace("Z", "+00:00")) < now - FOLLOW_UP_AFTER))


def remote_location(
    path: Any, metadata: dict[str, Any], *, catalog: bool = False,
) -> tuple[str | None, str | None]:
    """Recognize explicitly recorded remote paths and NERSC's distinctive roots."""
    # Preserve the old treatment of local paths that carry the workstation's host.
    local = isinstance(path, str) and path.startswith(LOCAL_PATH_PREFIXES)
    identify = catalog_machine_id if catalog and not local else machine_id
    keys = ("machine", "remote_host", "host", "source_host")
    if catalog:
        # The physics device can be stored in machine alongside the execution site.
        keys = ("target_machine", *keys, "ssh_host")
    host = next(
        (machine for key in keys
         if (machine := identify(metadata.get(key)))),
        None,
    )
    if not isinstance(path, str):
        return host, None
    if path.startswith("ssh://"):
        try:
            url = urlsplit(path)
            explicit = identify(url.hostname)
            if catalog and (not explicit or url.port == 0):
                return None, None
            host = explicit or host
            path = unquote(url.path)
        except ValueError:
            return host, None
    elif match := re.fullmatch(r"([^/]+):(/.*)", path):
        explicit = identify(match[1])
        if catalog and (not explicit or match[2].startswith("//")):
            return None, None
        host = explicit or host
        path = match[2]
    host = host or path_machine(path)
    if not host or not path.startswith("/") or path.startswith(LOCAL_PATH_PREFIXES):
        return host, None
    return host, posixpath.normpath(path)


def entity_location(
    row: sqlite3.Row, metadata: dict[str, Any], *, catalog: bool = False,
) -> tuple[str | None, str | None]:
    path = metadata.get("remote_path") or metadata.get("remote_root") or row["path"]
    return remote_location(path, metadata, catalog=catalog)


def _first_job_id(*values: Any) -> str | None:
    for value in values:
        if type(value) is int and value > 0:
            return str(value)
        if isinstance(value, str) and value.strip().casefold() not in {"", "0", "none", "unknown", "null", "-"}:
            return value.strip()
    return None


def current_job_id(metadata: dict[str, Any], status: str) -> str | None:
    """A last-job hint alone cannot establish a new attempt."""
    scheduler = record(metadata.get("scheduler"))
    remote = record(metadata.get(STATUS_SYNC_OBSERVATION))
    return _first_job_id(
        remote.get("job_id") if remote.get("local_status") == status else None,
        scheduler.get("current_job_id"), metadata.get("slurm_job_id"), metadata.get("pbs_job_id"),
        metadata.get("job_id"), scheduler.get("job_id"), metadata.get("scheduler_job_id"),
    )


def recorded_job_id(metadata: dict[str, Any], status: str) -> str | None:
    return current_job_id(metadata, status) or _first_job_id(
        record(metadata.get(STATUS_SYNC_OBSERVATION)).get("last_job_id"),
        record(metadata.get("scheduler")).get("last_job_id"), metadata.get("last_slurm_job_id"),
    )


def directory_fingerprint(metadata: dict[str, Any]) -> str | None:
    fingerprint = metadata.get("directory_fingerprint")
    if (metadata.get("fingerprint_method") == GX_FINGERPRINT_METHOD
            and isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint)):
        return fingerprint
    return None


def archive_destination(relation: dict[str, Any], path: Any) -> str | None:
    destination = relation.get("hpss_path") or path
    return destination if isinstance(destination, str) and destination.strip() else None


def archive_reports_completion(status: str) -> bool:
    """Any label is valid. Only an affirmative status supports a completion claim."""
    return status.casefold() in {"available", "complete", "completed", "verified"}


def full_directory_revision(archive: dict[str, Any], archive_type: str) -> bool:
    return (
        archive_type == "hpss_archive_revision"
        and archive.get("archive_policy") == "directory_snapshot"
        and archive.get("verification_level") == "FULL_INVENTORY"
        and not archive.get("exclude_restart_files")
    )


def run_archive_evidence(
    row: sqlite3.Row,
    source: dict[str, Any],
    relation: dict[str, Any],
    archive: dict[str, Any],
    artifact: dict[str, Any],
    archive_type: str,
    *,
    archive_status: str,
    archive_path: str | None,
) -> tuple[int, str, str]:
    if not archive_path:
        return -1, "review", "An archive is linked but its location is missing."
    if not archive_reports_completion(archive_status):
        detail = ("The archive covers only part of the run directory."
                  if archive_status.casefold() == "partial"
                  else "The recorded status does not confirm a complete archive.")
        if archive.get("exclude_restart_files"):
            detail += " Restart files were excluded."
        return 0, "review", detail

    machine, path = entity_location(row, source)
    recorded_paths = {
        remote_location(value, {"machine": archive.get("source_host") or machine})
        for value in (archive.get("source_path"), archive.get("source_resolved_path"),
                      relation.get("source_path"), artifact.get("source_path"))
        if value
    }
    if not machine or not path or (machine, path) not in recorded_paths:
        return 0, "review", "A linked archive exists, but its source directory match is unverified."
    if archive.get("source_entity_uid") and archive["source_entity_uid"] != row["uid"]:
        return 0, "review", "The archive revision identifies a different source entity."

    fingerprint = directory_fingerprint(archive)
    verified_at = utc_stamp(archive.get("verification_completed_at_utc"))
    if not full_directory_revision(archive, archive_type):
        if archive.get("exclude_restart_files"):
            return 1, "review", "The historical archive excluded restart files by policy."
        return 1, "review", "An archive is recorded. Full directory verification is unavailable."

    # A source observation uses the planner inventory fields for this exact path.
    inventory = record(source.get("latest_source_inventory"))
    observed_at = utc_stamp(inventory.get("observed_at_utc"))
    current_fingerprint = directory_fingerprint(inventory)
    observed_path = remote_location(inventory.get("source_path"), {"machine": machine})
    if fingerprint and current_fingerprint and verified_at and observed_at and observed_path == (machine, path):
        if current_fingerprint == fingerprint and observed_at >= verified_at:
            return 4, "archived", "The verified archive matches the last recorded source inventory."
        if current_fingerprint != fingerprint and observed_at > verified_at:
            return 3, "review", "The recorded source inventory changed after this archive was verified."
    return 2, "review", "A full archive was verified. The latest source inventory has not been matched."
