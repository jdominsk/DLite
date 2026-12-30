"""Checkpoint and execution evidence from verified remote status observations."""
from __future__ import annotations

import json
import sqlite3

from .db import has_event_table
from .project_metadata import STATUS_SYNC_OBSERVATION, observation, record, utc_stamp
from .restart import attempt_changed, attempt_id
from .run_evidence import current_job_id, object_json, run_state


def _step(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def progress_fields(record: dict) -> dict:
    """A completed step need not have been checkpointed."""
    fields = {}
    path = record.get("checkpoint_path")
    if isinstance(path, str) and path.strip():
        fields["checkpoint_path"] = path
    for name in ("saved_step", "completed_step"):
        step = _step(record.get(name))
        if step is not None:
            fields[name] = step
    return fields


def attempt_history(conn: sqlite3.Connection, entity_id: int, *, limit: int = 5) -> list[dict]:
    """Read recent attempts for one already scoped run, newest first."""
    try:
        rows = conn.execute(
            """SELECT status, metadata_json FROM event
               WHERE entity_id=? AND event_type='remote_attempt' ORDER BY id DESC LIMIT ?""",
            (entity_id, limit),
        )
    except sqlite3.OperationalError:
        # Avoid an extra schema lookup per dashboard run on current catalogs.
        if not has_event_table(conn):
            return []
        raise
    return [dict(object_json(raw), status=status) for status, raw in rows]


def record_attempt(conn: sqlite3.Connection, entity_id: int, status: str, metadata: dict) -> None:
    """Save one evolving record per monitored attempt in the caller's transaction."""
    if run_state(status) not in {"running", "completed", "attention"}:
        return
    sync = record(metadata.get(STATUS_SYNC_OBSERVATION))
    if sync.get("local_status") != status or not utc_stamp(sync.get("observed_at")):
        return
    attempt = attempt_id(metadata)
    job = current_job_id(metadata, status)
    if not job and type(sync.get("last_job_id")) in (int, str):
        job = str(sync["last_job_id"]).strip() or None
    start = utc_stamp(metadata.get("started_at"))
    if not (attempt or job or start):
        return  # A poll without an identity cannot establish a separate attempt.
    snapshot = {
        "attempt_id": attempt, "job_id": job, "started_at": start, "observed_at": observation(metadata, status=status),
        **progress_fields(metadata),
    }
    for key in ("finished_at", "exit_code", "stop_reason"):
        if key in sync:
            snapshot[key] = sync[key]
    snapshot = {key: value for key, value in snapshot.items() if value is not None}
    previous = conn.execute(
        """SELECT id, status, metadata_json FROM event
           WHERE entity_id=? AND event_type='remote_attempt' ORDER BY id DESC LIMIT 1""", (entity_id,),
    ).fetchone()
    if previous:
        event_id, prior_status, raw = previous
        prior = object_json(raw)
        matched = any(snapshot.get(key) and snapshot[key] == prior.get(key)
                      for key in ("attempt_id", "job_id", "started_at"))
        if matched and not attempt_changed(prior, prior_status, snapshot, status):
            # Identity and checkpoint fields have already been reconciled by
            # prepare_run_update. Never restore half of an old path/step pair.
            if status == prior_status:
                for key in ("finished_at", "exit_code", "stop_reason"):
                    if key in prior:
                        snapshot.setdefault(key, prior[key])
            conn.execute("UPDATE event SET status=?, metadata_json=? WHERE id=?",
                         (status, json.dumps(snapshot, sort_keys=True), event_id))
            return
    conn.execute("INSERT INTO event(entity_id, event_type, status, metadata_json) VALUES (?, 'remote_attempt', ?, ?)",
                 (entity_id, status, json.dumps(snapshot, sort_keys=True)))
