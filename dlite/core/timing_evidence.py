"""Dated observations recovered without changing the operational run record."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import sqlite3

from .project_metadata import latest, utc_stamp
from .restart import attempt_id
from .run_evidence import RUN_TYPES, current_job_id, object_json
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


def recovered_times(conn: sqlite3.Connection, rows: dict, metadata: dict) -> dict[int, dict]:
    """Read all matching receipts once per database, keeping estimates below direct evidence."""
    result = {}
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event'").fetchone():
        return result
    for entity_id, raw, created in conn.execute(
        "SELECT entity_id,metadata_json,created_at FROM event WHERE event_type='simulation_timing' ORDER BY id"
    ):
        if entity_id not in rows:
            continue
        fields = object_json(raw)
        if not _matches(rows[entity_id], metadata[entity_id], fields):
            continue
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
