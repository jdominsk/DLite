"""Keep the current job, attempt and saved checkpoint coherent across catalog writes."""
from __future__ import annotations

import json
import sqlite3

from .project_metadata import observation, record, utc_stamp
from .run_evidence import current_job_id


CHECKPOINT_FIELDS = {"checkpoint_path", "saved_step"}
ATTEMPT_FIELDS = {"attempt_id", "started_at", "last_progress_check_utc", *CHECKPOINT_FIELDS}


def _attempt(metadata: dict) -> str | None:
    value = metadata.get("attempt_id")
    if type(value) in (str, int):
        return str(value).strip() or None
    return None


def newer_matching_progress(previous: dict, incoming: dict, status: str, incoming_status: str) -> str | None:
    """A protected status can still receive dated progress for its own attempt."""
    if not CHECKPOINT_FIELDS.intersection(incoming) or incoming_status.strip().lower() in {"planned", "prepared"}:
        return None
    old_job, new_job = current_job_id(previous, status), current_job_id(incoming, incoming_status)
    old_attempt, new_attempt = _attempt(previous), _attempt(incoming)
    if (new_job and new_job != old_job) or (new_attempt and new_attempt != old_attempt):
        return None
    if not (new_job or new_attempt):
        return None
    stamp = (utc_stamp(incoming["last_progress_check_utc"]) if "last_progress_check_utc" in incoming
             else observation(incoming, status=incoming_status))
    if stamp and stamp > (observation(previous, status=status) or ""):
        return stamp
    return None


def prepare_run_update(
    conn: sqlite3.Connection, row: sqlite3.Row, previous: dict, incoming: dict, status: str,
) -> None:
    """Remove incompatible inherited fields before merging an accepted update.

    The caller owns the transaction. History and the current entity must commit
    or roll back together. The files and the entity's restart links stay intact.
    """
    old_job = current_job_id(previous, row["status"])
    new_job = current_job_id(incoming, status)
    old_attempt, new_attempt = _attempt(previous), _attempt(incoming)
    changed_job = new_job is not None and new_job != old_job
    changed_attempt = new_attempt is not None and new_attempt != old_attempt
    # A previously missing ID can be filled in when the other ID still matches.
    same_job = new_job is not None and new_job == old_job
    same_attempt = new_attempt is not None and new_attempt == old_attempt
    boundary = ((changed_job and (old_job is not None or not same_attempt))
                or (changed_attempt and (old_attempt is not None or not same_job)))
    # Never present an old step beside a different path or vice versa.
    changed_checkpoint = any(key in incoming and incoming[key] != previous.get(key) for key in CHECKPOINT_FIELDS)
    if boundary or changed_checkpoint:
        if any(previous.get(key) is not None for key in CHECKPOINT_FIELDS):
            prior = {key: previous[key] for key in ATTEMPT_FIELDS if key in previous}
            prior.update(job_id=old_job, observed_at=observation(previous, status=row["status"]))
            conn.execute(
                "INSERT INTO event(entity_id, event_type, status, metadata_json) VALUES (?, ?, ?, ?)",
                (row["id"], "checkpoint_superseded", row["status"], json.dumps(prior, sort_keys=True)),
            )
        for key in (ATTEMPT_FIELDS if boundary else CHECKPOINT_FIELDS | {"last_progress_check_utc"}):
            previous.pop(key, None)
    if changed_job or (boundary and not new_job):
        # Job aliases can outrank a newer field in another format. Keep unrelated
        # scheduler settings, including the queue, when retiring the old job.
        for key in ("job_id", "slurm_job_id", "pbs_job_id", "last_slurm_job_id"):
            previous.pop(key, None)
        scheduler = record(previous.get("scheduler"))
        for key in ("current_job_id", "job_id", "last_job_id", "checked_at", "job_state"):
            scheduler.pop(key, None)
        if not scheduler and isinstance(previous.get("scheduler"), dict):
            previous.pop("scheduler")
    if isinstance(incoming.get("scheduler"), dict) and isinstance(previous.get("scheduler"), dict):
        incoming["scheduler"] = {**previous["scheduler"], **incoming["scheduler"]}
