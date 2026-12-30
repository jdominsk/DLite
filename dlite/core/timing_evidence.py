"""Dated observations recovered without changing the operational run record."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from itertools import islice
import re
import sqlite3

from .project_metadata import OBSERVATION_TIMES, STATUS_SYNC_OBSERVATION, latest, record, utc_stamp
from .restart import ATTEMPT_FIELDS, attempt_id
from .run_evidence import RUN_TYPES, current_attempt_metadata, current_job_id, object_json, recorded_job_id
from .simulation_times import same_execution


@dataclass(frozen=True)
class TimingEvidence:
    source: str
    source_path: str
    activity_at: str | None = None
    observed_at: str | None = None
    job_id: str | None = None
    attempt_id: str | None = None
    case_id: str | None = None

    def fields(self) -> dict:
        labels = {"worker_end": "Worker end time", "worker_start": "Worker start time",
                  "worker_status": "Worker status transition", "worker_check": "Worker status check",
                  "output": "Output modification (estimate)", "log": "Run log modification (estimate)"}
        if self.source not in labels or not self.source_path:
            raise ValueError("Expected a known source and a registered evidence path.")
        fields = {k: v for k, v in asdict(self).items() if v is not None}
        if not all(isinstance(v, str) and v.strip() for v in fields.values()):
            raise ValueError("Invalid evidence fields.")
        for key in ("activity_at", "observed_at"):
            if key in fields:
                stamp = utc_stamp(fields[key])
                if not stamp or stamp > utc_stamp(datetime.now(timezone.utc).isoformat()):
                    raise ValueError("Invalid or future timestamp.")
                fields[key] = stamp
        if self.source in {"output", "log"} and self.observed_at:
            raise ValueError("File modification does not establish a status check.")
        if self.source == "worker_check":
            if not self.observed_at or self.activity_at:
                raise ValueError("A check alone cannot date a run.")
        elif not self.activity_at or (self.observed_at and fields["activity_at"] > fields["observed_at"]):
            raise ValueError("Missing activity or activity later than its observation.")
        return {**fields, "activity_source": labels[self.source]}


def _matches(row, metadata: dict, evidence: dict) -> bool:
    if evidence.get("run_path") != row["path"]:
        return False
    if evidence.get("remote_path") != metadata.get("remote_path"):
        return False
    if current_job_id(metadata, row["status"]) and not evidence.get("job_id"):
        return False
    if attempt_id(metadata) and not evidence.get("attempt_id"):
        return False
    case_id = metadata.get("case_id")
    if case_id is not None and evidence.get("case_id") not in (None, str(case_id)):
        return False
    return same_execution(metadata, row["status"], evidence)


def record_timing(conn: sqlite3.Connection, row: sqlite3.Row, evidence: TimingEvidence) -> bool:
    """One event per distinct receipt. Caller owns project scoping and transaction."""
    if not conn.in_transaction or row["type"] not in RUN_TYPES:
        raise ValueError("Expected a scoped simulation in a transaction.")
    metadata = object_json(row["metadata_json"])
    fields = {**evidence.fields(), "run_path": row["path"], "remote_path": metadata.get("remote_path")}
    fields.setdefault("attempt_id", attempt_id(metadata))
    fields.setdefault("job_id", current_job_id(metadata, row["status"]))
    if metadata.get("case_id") is not None:
        fields.setdefault("case_id", str(metadata["case_id"]))
    current = conn.execute("SELECT * FROM entity WHERE id = ?", (row["id"],)).fetchone()
    if not current or any(current[k] != row[k] for k in ("uid", "type", "status", "path", "metadata_json")):
        raise ValueError("Simulation changed while preparing timing evidence.")
    if not _matches(row, metadata, fields):
        raise ValueError("Conflicting case or attempt identity.")
    serialized = json.dumps(fields, sort_keys=True)
    return conn.execute("""
        INSERT INTO event(entity_id, event_type, metadata_json)
        SELECT ?, 'simulation_timing', ? WHERE NOT EXISTS (
            SELECT 1 FROM event WHERE entity_id=? AND event_type='simulation_timing' AND metadata_json=?
        )""", (row["id"], serialized, row["id"], serialized)).rowcount == 1


_RUN_EVIDENCE = {
    *ATTEMPT_FIELDS, *OBSERVATION_TIMES, STATUS_SYNC_OBSERVATION, "status_review", "status_disposition",
    "execution", "submitted_at", "submitted_at_utc", "started_at_utc", "finished_at", "finished_at_utc",
    "start_time_utc", "last_attempt_start_utc", "last_attempt_end_utc", "progress_at", "status_at",
    "last_status_check", "remote_status_checked_at",
}


def corroborates_pool_finish(
    conn: sqlite3.Connection, row: sqlite3.Row, metadata: dict, remote: dict,
) -> bool:
    """Require a prior worker end for the same previously untracked execution."""
    start = utc_stamp(remote.get("started_at"))
    end = utc_stamp(remote.get("finished_at"))
    checked = utc_stamp(remote.get("observed_at"))
    created = utc_stamp(row["created_at"], sqlite=True)
    edited = utc_stamp(row["updated_at"], sqlite=True)
    attempt = attempt_id(remote)
    if not (created and start and end and edited and checked and created <= start <= end <= edited < checked):
        return False
    if (not re.fullmatch(r"[1-9][0-9]*", attempt or "")
            or remote.get("status_time_source") == "updated_at" or utc_stamp(remote.get("status_at")) != end
            or type(remote.get("exit_code")) is not int or remote["exit_code"] != 0
            or remote.get("job_state") or remote.get("stop_reason")):
        return False
    # Preparing another run can reuse the very same pool ID and directory.
    scheduler = record(metadata.get("scheduler"))
    if (recorded_job_id(metadata, row["status"]) or any(metadata.get(k) is not None for k in _RUN_EVIDENCE)
            or any(scheduler.get(k) is not None for k in ("job_state", "checked_at", "pbs_record_checked_at"))):
        return False
    for key in ("prepared_at", "prepared_at_utc"):
        if key in metadata and not created <= (utc_stamp(metadata[key], sqlite=True) or "") <= start:
            return False

    # Read again under the apply lock. Events can change without bumping the entity version.
    confirmed = False
    for kind, raw in conn.execute(
        """SELECT event_type, metadata_json FROM event WHERE entity_id=?
           AND event_type IN ('simulation_timing', 'remote_attempt', 'checkpoint_superseded')""", (row["id"],)
    ):
        saved = object_json(raw)
        if (kind != "simulation_timing" or not _matches(row, metadata, saved)
                or saved.get("source") != "worker_end" or saved.get("source_path") != remote["pool_path"]
                or saved.get("case_id") != remote["case_id"] or attempt_id(saved) != attempt
                or saved.get("job_id") != remote.get("job_id") or utc_stamp(saved.get("activity_at")) != end):
            return False
        seen = utc_stamp(saved.get("observed_at"))
        if not seen or seen >= checked:
            return False
        confirmed |= seen > edited
    return confirmed


def _matching_receipts(
    conn: sqlite3.Connection, rows: dict[int, sqlite3.Row], metadata: dict[int, dict],
) -> Iterator[tuple[int, dict, str]]:
    """Match only selected entities. Compact reads can supply a sparse metadata cache."""
    if not rows or not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event'").fetchone():
        return
    keys = iter(rows)
    while batch := tuple(islice(keys, 500)):
        placeholders = ",".join("?" for _ in batch)
        for key, raw, created in conn.execute(
            f"""SELECT entity_id, metadata_json, created_at FROM event
                WHERE event_type='simulation_timing' AND entity_id IN ({placeholders})
                ORDER BY entity_id, id""", batch,
        ):
            if key not in metadata:
                metadata[key] = object_json(rows[key]["metadata_json"])
            fields = object_json(raw)
            if _matches(rows[key], current_attempt_metadata(metadata[key]), fields):
                yield key, fields, created


def recovered_checks(
    conn: sqlite3.Connection, rows: dict[int, sqlite3.Row], metadata: dict[int, dict],
) -> dict[int, str]:
    """A worker observation can date a status check. Event creation and output times cannot."""
    checks = {}
    for key, fields, _ in _matching_receipts(conn, rows, metadata):
        if stamp := utc_stamp(fields.get("observed_at")):
            checks[key] = max(checks.get(key, ""), stamp)
    return checks


def recovered_times(conn: sqlite3.Connection, rows: dict, metadata: dict) -> dict[int, dict]:
    """Read matching receipts in batches, keeping estimates below direct evidence."""
    result = {}
    for entity_id, fields, created in _matching_receipts(conn, rows, metadata):
        item = result.setdefault(entity_id, {})
        item["observed_at"] = latest([item.get("observed_at"), utc_stamp(fields.get("observed_at"))])
        item["recorded_at"] = latest([item.get("recorded_at"), utc_stamp(created, sqlite=True)])
        activity = utc_stamp(fields.get("activity_at"))
        if not activity or not isinstance(fields.get("activity_source"), str):
            continue
        estimated = fields.get("source") in ("output", "log")
        if (not estimated, activity) > (not item.get("estimated", True), item.get("activity_at", "")):
            item.update(activity_at=activity, activity_source=fields["activity_source"], estimated=estimated)
    return result
