"""Separate simulation events, status observations and catalog writes."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any

from .project_metadata import STATUS_SYNC_OBSERVATION, latest, observation, record, utc_stamp
from .restart import attempt_id
from .run_evidence import current_job_id, run_state


def event_stamp(value: Any, *, now: datetime | None = None) -> str | None:
    """Accept explicit time zones and the SQLite UTC timestamp used by worker tables."""
    if not isinstance(value, str):
        return None
    sqlite = bool(re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?", value))
    try:
        stamp = utc_stamp(value, sqlite=sqlite)
    except OverflowError:
        return None
    if stamp and stamp <= utc_stamp(((now or datetime.now(timezone.utc)) + timedelta(minutes=5)).isoformat()):
        return stamp
    return None


def same_execution(metadata: dict, status: str, evidence: dict) -> bool:
    """Reject contradictory identities even if one job runs several attempts."""
    job = current_job_id(metadata, status)
    attempt = attempt_id(metadata)
    other_job = evidence.get("job_id")
    other_attempt = evidence.get("attempt_id", evidence.get("attempt"))
    return not ((job and other_job and job != str(other_job))
                or (attempt and other_attempt and attempt != str(other_attempt)))


def execution_event(
    status: str, evidence: dict, *, now: datetime | None = None,
) -> tuple[str | None, str | None]:
    """Prefer an explicit end to a status timestamp. Never date an execution from a poll."""
    timestamp = partial(event_stamp, now=now or datetime.now(timezone.utc))
    if not isinstance(status, str):
        return None, None
    if evidence.get("activity_source") in ("End of attempt", "Recorded progress", "Start of attempt",
                                           "Status transition", "Submission"):
        if retained := timestamp(evidence.get("activity_at")):
            return retained, evidence["activity_source"]
    state = run_state(status)
    end = (timestamp(evidence.get("finished_at")) or timestamp(evidence.get("finished_at_utc"))
           or timestamp(evidence.get("last_attempt_end_utc")))
    start = (timestamp(evidence.get("started_at")) or timestamp(evidence.get("started_at_utc"))
             or timestamp(evidence.get("start_time_utc")) or timestamp(evidence.get("last_attempt_start_utc")))
    progress = None if evidence.get("unchanged_progress") else timestamp(evidence.get("progress_at"))
    change = None if evidence.get("status_time_source") == "updated_at" else timestamp(evidence.get("status_at"))
    checked = timestamp(evidence.get("observed_at"))
    terminal = state in {"completed", "attention"} or status.casefold() == "archived"
    if checked:
        if start and start > checked:
            return None, None
        if end and end > checked:
            end = None
        if change and change > checked:
            change = None
        if progress and progress > checked:
            progress = None
    if terminal:
        if end and end >= (start or ""):
            return end, "End of attempt"
        if change and change >= (start or ""):
            return change, "Status transition"
    if progress and progress >= (start or ""):
        return progress, "Recorded progress"
    if start:
        return start, "Start of attempt"
    if state == "running" and change:
        return change, "Status transition"
    if state == "pending" and change and (evidence.get("source") == "polaris"
                                         or evidence.get("evidence") == "Slurm working directory"):
        return change, "Submission"
    if submitted := timestamp(evidence.get("submitted_at")):
        return submitted, "Submission"
    return None, None


def simulation_observation(status: str, metadata: dict, *, worker_check: str | None = None) -> str | None:
    """Latest status check, including legacy fields and matching worker evidence."""
    sync = record(metadata.get(STATUS_SYNC_OBSERVATION))
    # Without a matching execution, keep independent dates but ignore the nested sync.
    sync_status = status if not sync or same_execution(metadata, status, sync) else None
    return latest([observation(metadata, status=sync_status),
                   utc_stamp(metadata.get("last_status_check")),
                   utc_stamp(metadata.get("remote_status_checked_at")),
                   utc_stamp(record(metadata.get("scheduler")).get("pbs_record_checked_at")),
                   utc_stamp(worker_check)])


def simulation_times(row, metadata: dict, *, attempts=(), recovered=None, now: datetime | None = None) -> dict:
    """Derive dates for existing records without rewriting the project or its history."""
    now = now or datetime.now(timezone.utc)
    timestamp = partial(event_stamp, now=now)
    execution_time = partial(execution_event, now=now)
    status = row["status"]
    sync = record(metadata.get(STATUS_SYNC_OBSERVATION))
    if sync.get("local_status") != status or not same_execution(metadata, status, sync):
        sync = {}
    checked = simulation_observation(status, metadata, worker_check=record(recovered).get("observed_at"))
    activity, source = execution_time(status, sync)
    execution = record(metadata.get("execution"))
    if not activity:
        # Packet imports may leave a previous finish in top-level metadata.
        # Use only the current attempt when a verified observation is present.
        if sync:
            activity, source = execution_time(status, {"started_at": metadata.get("started_at")})
        else:
            activity, source = execution_time(status, metadata)
            if same_execution(metadata, status, execution):
                dated, label = execution_time(status, execution)
                if dated and dated > (activity or ""):
                    activity, source = dated, label
    if not activity:
        for attempt in attempts:
            if same_execution(metadata, status, attempt):
                activity, source = execution_time(attempt.get("status"), attempt)
                if activity:
                    break
    updated = utc_stamp(row["updated_at"], sqlite=True)
    estimated = False
    if recovered:
        updated = latest([updated, utc_stamp(recovered.get("recorded_at"))])
        stamp = timestamp(recovered.get("activity_at"))
        if stamp and (not activity or (not recovered.get("estimated") and stamp > activity)):
            activity, source = stamp, recovered.get("activity_source")
            estimated = bool(recovered.get("estimated"))
    if not activity and run_state(status) != "pending":
        # Use recorded output metadata only. Never stat user files on dashboard refresh.
        remote = record(metadata.get("remote_metadata"))
        families = record(remote.get("output_families"))
        last_seen = timestamp(remote.get("checked_at"))
        modified = latest([timestamp(record(record(family).get("latest")).get("modified_at"))
                           for family in families.values()])
        if modified and last_seen and modified <= last_seen:
            activity, source, estimated = modified, "Output modification (estimate)", True
    return {"activity_at": activity, "activity_source": source, "activity_estimated": estimated,
            "observed_at": checked, "updated_at": updated}
