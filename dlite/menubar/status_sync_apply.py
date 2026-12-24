"""Preview and apply status observations for existing project runs only."""
from __future__ import annotations

import json
import posixpath
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dlite.core.attempt_history import progress_fields, record_attempt
from dlite.core.hpc_sites import SITES
from dlite.core.repository import LiteRepository
from dlite.core.simulation_times import execution_event
from dlite.core.restart import PROGRESS_FIELDS, attempt_changed, attempt_id, prepare_run_update
from dlite.core.timing_evidence import corroborates_pool_finish

if __package__:
    from .snapshot import (FOLLOW_UP_AFTER, RUN_TYPES, STATUS_SYNC_OBSERVATION, ReadOnlyRepository,
                           latest, observation, review_version as _row_version, run_state, utc_stamp)
    from .status_sync_plan import PBS_ENTITY_TYPES, PBS_JOB_ID, resolve_plan
    from .status_sync_polaris import _pbs_terminal_status
    from .status_sync_slurm import _SLURM_ALLOCATION, _slurm_terminal_status
else:  # Launched as a bundled helper beside snapshot.py.
    from snapshot import (FOLLOW_UP_AFTER, RUN_TYPES, STATUS_SYNC_OBSERVATION, ReadOnlyRepository,
                          latest, observation, review_version as _row_version, run_state, utc_stamp)
    from status_sync_plan import PBS_ENTITY_TYPES, PBS_JOB_ID, resolve_plan
    from status_sync_polaris import _pbs_terminal_status
    from status_sync_slurm import _SLURM_ALLOCATION, _slurm_terminal_status

if TYPE_CHECKING:
    from .status_sync_plan import CaseSync, StatusSyncPlan


WORKER_STATUSES = {
    "PENDING": "PENDING", "TORUN": "TORUN", "RESTART": "RESTART",
    "RUNNING": "RUNNING", "CLAIMED": "RUNNING",
    "SUCCESS": "SUCCESS", "DONE": "SUCCESS", "COMPLETED": "SUCCESS",
    "CRASHED": "CRASHED", "ERROR": "CRASHED", "FAILED": "CRASHED",
    "INTERRUPTED": "INTERRUPTED",
}
STOPPED_STEP_STATES = {"BOOT_FAIL", "CANCELLED", "DEADLINE", "NODE_FAIL", "PREEMPTED", "TIMEOUT"}
PBS_STATES = {"R": {"RUNNING"}, "Q": {"PENDING"}, "W": {"PENDING"},
              "F": {"SUCCESS", "CRASHED", "INTERRUPTED"}}
POOL_FIELDS = ("_site_token", "submission_uid", "submitted_at", "dependent_job_ids",
               "status", "observed_at", "status_at", "status_time_source", "job_id", "job_state", "attempt_id",
               "started_at", "finished_at", "exit_code", "stop_reason", "progress_at", *PROGRESS_FIELDS)


class _WritableRepository(LiteRepository):
    def __init__(self, path: Path):
        self.db_path = path
        self.conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)
        self.conn.row_factory = sqlite3.Row


def _project_runs(repo: LiteRepository, project_uid: str, source: str) -> dict[str, sqlite3.Row]:
    project = repo.conn.execute(
        "SELECT 1 FROM entity WHERE uid = ? AND type = ?", (project_uid, repo.project_entity_type)
    ).fetchone()
    if project is None:
        return {}
    types = PBS_ENTITY_TYPES if source in {"polaris", "pbs"} else RUN_TYPES
    return {
        row["uid"]: row for row in repo.list_entities(project_uid=project_uid)
        if row["type"] in types
    }


def _metadata(row: sqlite3.Row) -> dict[str, Any] | None:
    try:
        metadata = json.loads(row["metadata_json"])
    except (TypeError, ValueError):
        return None
    return metadata if isinstance(metadata, dict) else None


def _remote_run_dir(value: Any, pool_path: str) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return posixpath.normpath(posixpath.join(posixpath.dirname(pool_path), value))


def _submission_matches(plan, item, uid, case=None):
    """Verify a site receipt. Only a standalone run can inherit an allocation's exit."""
    job, state, status = item.get("job_id"), item.get("job_state"), item.get("status")
    submitted = utc_stamp(item.get("submitted_at"))
    observed = utc_stamp(item.get("observed_at"))
    if not (uid and item.get("submission_uid") == uid and isinstance(job, str)
            and isinstance(state, str) and isinstance(status, str)
            and submitted and observed and submitted <= observed):
        return False
    if case and (not case.run_dir or case.run_dir != item.get("run_dir") or case.case_id is not None
                 or item.get("case_id") is not None or item.get("pool_path") is not None
                 or (case.job_id and case.job_id != job)):
        return False
    pbs = SITES.get(plan.machine) == "pbs"
    if (plan.machine not in SITES
            or not (PBS_JOB_ID if pbs else _SLURM_ALLOCATION).fullmatch(job)):
        return False
    kind = item.get("evidence_kind")
    if status in ("PENDING", "RUNNING"):
        if kind in ("pbs_receipt", "slurm_accounting") or (
                case and (item.get("finished_at") or item.get("exit_code") is not None)):
            return False
        return status in PBS_STATES.get(state, ()) if pbs else state == status
    event = utc_stamp(item.get("status_at"))
    started = utc_stamp(item.get("started_at"))
    finished = utc_stamp(item.get("finished_at"))
    code = item.get("exit_code")
    if (not case or (plan.source == "folders" and not case.standalone)
            or not event or not submitted <= event <= observed
            or (item.get("started_at") is not None and not (started and submitted <= started <= event))
            or (item.get("finished_at") is not None and finished != event)
            or (code is not None and type(code) is not int)):
        return False
    if pbs:
        return (state == "F" and kind == "pbs_receipt"
                and _pbs_terminal_status(item.get("substate"), code) == status)
    return (kind == "slurm_accounting" and item.get("evidence") == "Slurm accounting"
            and started is not None and finished == event and _slurm_terminal_status(state, code) == status)


def _scoped_matches(
    plan: StatusSyncPlan, observations: list[dict[str, Any] | None],
) -> dict[str, tuple[CaseSync, dict[str, Any]]]:
    if plan.source in {"polaris", "pbs"}:
        by_job_id = {case.job_id: case for case in plan.pbs_jobs}
        by_uid = {case.uid: case for case in plan.pbs_jobs}
        pbs_matches = defaultdict(list)
        for remote in observations:
            if not isinstance(remote, dict) or not isinstance(job_id := remote.get("job_id"), str):
                continue
            case = by_job_id.get(job_id)
            if "submission_uid" in remote or remote.get("evidence_kind") == "pbs_receipt":
                uid = remote.get("submission_uid")
                target = by_uid.get(uid) if isinstance(uid, str) else None
                if not target or (case and case != target) or not _submission_matches(plan, remote, uid, target):
                    continue
                case = target
            state, status = remote.get("job_state"), remote.get("status")
            if (case is None or remote.get("_site_uid", case.uid) != case.uid
                    or (case.run_dir and remote.get("run_dir") not in (None, case.run_dir))
                    or not isinstance(state, str) or not isinstance(status, str)
                    or status not in PBS_STATES.get(state, ())):
                continue
            evidence = {**remote, "source": plan.source, "run_dir": case.run_dir, "evidence": f"PBS job {job_id}"}
            pbs_matches[case.uid].append((case, evidence))
        return {uid: items[0] for uid, items in pbs_matches.items() if len(items) == 1}

    if plan.source == "folders":
        by_identity = {(case.run_dir, case.case_id): case for case in plan.folders}
        folder_matches = defaultdict(list)
        for remote in observations:
            if not isinstance(remote, dict) or not isinstance(directory := remote.get("run_dir"), str):
                continue
            case_id = remote.get("case_id")
            if case_id is not None and not isinstance(case_id, str):
                continue
            case = by_identity.get((directory, case_id))
            evidence = remote.get("evidence")
            if case is None or remote.get("_site_uid", case.uid) != case.uid:
                continue
            if remote.get("evidence_kind") in ("pbs_workdir", "pbs_output_paths"):
                job = remote.get("job_id")
                state = remote.get("job_state")
                submitted = utc_stamp(remote.get("submitted_at"))
                observed = utc_stamp(remote.get("observed_at"))
                event = utc_stamp(remote.get("status_at"))
                if (plan.machine != "polaris" or not case.standalone or case.job_id or case_id is not None
                        or remote.get("submission_uid") != case.uid
                        or not isinstance(job, str) or not PBS_JOB_ID.fullmatch(job)
                        or not isinstance(state, str) or remote.get("status") not in PBS_STATES.get(state, ())
                        or not submitted or not observed or not submitted <= observed
                        or submitted < (utc_stamp(case.updated_at, sqlite=True) or "")
                        or (state == "F" and not event) or (event and event < submitted)):
                    continue
            elif "submission_uid" in remote or remote.get("evidence_kind") in ("pbs_receipt", "slurm_accounting"):
                if not _submission_matches(plan, remote, case.uid, case):
                    continue
            elif evidence == "Slurm working directory":
                if (case_id is not None or not case.job_id or remote.get("job_id") != case.job_id
                        or remote.get("status") not in ("PENDING", "RUNNING")
                        or remote.get("job_state") != remote["status"]):
                    continue
            elif remote.get("evidence_kind") == "slurm_log_paths":
                claimed_at = utc_stamp(case.started_at)
                started_at = utc_stamp(remote.get("started_at"))
                ended_at = utc_stamp(remote.get("status_at"))
                job_id = remote.get("job_id")
                job_state = remote.get("job_state")
                if (case_id is not None or not case.stdout_log or not case.stderr_log
                        or evidence != case.stdout_log or remote.get("stderr_log") != case.stderr_log
                        or remote.get("status") != "INTERRUPTED" or not isinstance(job_state, str)
                        or job_state not in STOPPED_STEP_STATES
                        or not isinstance(job_id, str) or not re.fullmatch(r"\d+(?:_\d+)?\.\d+", job_id)
                        or not claimed_at or not started_at or not ended_at or not claimed_at <= started_at <= ended_at):
                    continue
            elif evidence not in case.logs or remote.get("status") not in ("SUCCESS", "CRASHED", "INTERRUPTED"):
                continue
            folder_matches[case.uid].append((case, {**remote, "source": "folders"}))
        return {uid: items[0] for uid, items in folder_matches.items() if len(items) == 1}

    # A pool-local ID or directory can identify a run, but contradictory or
    # ambiguous keys never do. A run with multiple candidate rows is skipped.
    by_id: dict[tuple[str, str], list[CaseSync]] = defaultdict(list)
    by_dir: dict[tuple[str, str], list[CaseSync]] = defaultdict(list)
    uid_counts = Counter(case.uid for pool in plan.pools for case in pool.cases)
    for pool in plan.pools:
        for case in pool.cases:
            if case.case_id:
                by_id[pool.path, case.case_id].append(case)
            if case.run_dir:
                by_dir[pool.path, case.run_dir].append(case)

    pool_uids = {pool.path: pool.pool_uid for pool in plan.pools}
    matches = defaultdict(list)
    for remote in observations:
        if not isinstance(remote, dict) or not isinstance(pool_path := remote.get("pool_path"), str):
            continue
        if "submission_uid" in remote and not _submission_matches(plan, remote, pool_uids.get(pool_path)):
            continue
        remote_id = remote.get("case_id")
        case_id = str(remote_id) if type(remote_id) in (str, int) else None
        run_dir = _remote_run_dir(remote.get("run_dir"), pool_path)
        candidates = by_id.get((pool_path, case_id), []) if case_id else []
        if run_dir:
            candidates = candidates + by_dir.get((pool_path, run_dir), [])
        eligible = {
            case.uid: case for case in candidates
            if uid_counts[case.uid] == 1
            and (not case.case_id or not case_id or case.case_id == case_id)
            and (not case.run_dir or not run_dir or case.run_dir == run_dir)
        }
        if len(eligible) == 1:
            uid, case = next(iter(eligible.items()))
            if remote.get("_site_uid", uid) != uid:
                continue
            evidence = {
                **{key: remote[key] for key in POOL_FIELDS if key in remote},
                "pool_path": pool_path,
                "case_id": case_id,
                "run_dir": run_dir,
            }
            matches[uid].append((case, evidence))
    return {uid: items[0] for uid, items in matches.items() if len(items) == 1}


def _effective_observation(
    row: sqlite3.Row, metadata: dict[str, Any], remote: dict[str, Any], now: datetime,
    *, conn: sqlite3.Connection, case: CaseSync, worker_report: bool = False,
) -> tuple[str, dict[str, Any]] | None:
    raw_status = remote.get("status")
    raw_status = raw_status.strip().upper() if isinstance(raw_status, str) else ""
    status = WORKER_STATUSES.get(raw_status)
    observed_at = utc_stamp(remote.get("observed_at"))
    status_at = utc_stamp(remote.get("status_at"))
    if status is None or observed_at is None:
        return None
    if not (utc_stamp((now - FOLLOW_UP_AFTER).isoformat()) <= observed_at <= utc_stamp(now.isoformat())):
        return None
    if (remote.get("status_at") is not None and status_at is None) or (status_at and status_at > observed_at):
        return None

    previous = metadata.get(STATUS_SYNC_OBSERVATION)
    if previous is not None and not isinstance(previous, dict):
        return None
    current = row["status"]
    last_confirmed = observation(metadata, status=current)
    if last_confirmed and observed_at <= last_confirmed:
        return None

    current_key = current.strip().upper()
    current_worker_status = WORKER_STATUSES.get(current_key)
    unchanged = run_state(current) == run_state(status)
    if status in {"TORUN", "RESTART"}:
        unchanged = current_worker_status == status
    if {current_worker_status, status} == {"CRASHED", "INTERRUPTED"}:
        unchanged = False
    job_id = remote.get("job_id")
    job_state = remote.get("job_state")
    job_id = str(job_id) if type(job_id) in (str, int) else None
    job_state = job_state.upper() if isinstance(job_state, str) else None
    started_at = utc_stamp(remote.get("started_at"))
    finished_at = utc_stamp(remote.get("finished_at"))
    if ((remote.get("started_at") is not None and not started_at)
            or (remote.get("finished_at") is not None and not finished_at)
            or (started_at and started_at > (finished_at or observed_at))
            or (finished_at and finished_at > observed_at)):
        return None
    confirmed_running = job_id and job_state in {"RUNNING", "R"}
    if worker_report:
        if (status != "RUNNING" or confirmed_running or not status_at
                or status_at < utc_stamp((now - FOLLOW_UP_AFTER).isoformat())):
            return None
    elif status == "RUNNING" and not confirmed_running:
        return None
    attempt = attempt_id(remote)
    if remote.get("attempt_id") is not None and not attempt:
        return None
    # A fresh poll can return an old worker record even when its status
    # matches the local label. A different attempt must pass the time check.
    boundary = attempt_changed(metadata, current, remote, status)
    if not unchanged or boundary:
        catalog_at = utc_stamp(row["updated_at"], sqlite=True)
        local_at = latest([last_confirmed, catalog_at])
        transition_at = status_at
        if remote.get("submission_uid") or remote.get("source") in {"polaris", "pbs"}:
            if status in {"PENDING", "RUNNING"}:
                # Live state of the exact PBS ID is current even after requeue.
                transition_at = observed_at
            elif last_confirmed:
                # Compare terminal evidence with the last status observation.
                # An import timestamp is only a fallback when none was recorded.
                local_at = last_confirmed
        # A timestamp on an imported Running label can postdate the actual
        # end of the last attempt. Only exact case-specific Slurm accounting
        # can correct that ordering, and only without a later status check.
        accounted_stop = (
            remote.get("source") == "folders" and remote.get("case_id")
            and run_state(current) == "running" and status == "INTERRUPTED"
            and job_state in STOPPED_STEP_STATES and re.fullmatch(r"\d+(?:_\d+)?\.\d+", job_id or "")
            and started_at and status_at and started_at <= status_at
            and (not last_confirmed or status_at > last_confirmed)
        )
        if not transition_at:
            return None
        if local_at and transition_at <= local_at and not accounted_stop:
            # A later catalog edit can mask a completed, never-monitored pool run.
            # Only two matching worker checks can override that edit.
            if not (current_key == "PREPARED" and status == "SUCCESS" and not last_confirmed
                    and remote.get("pool_path") and not remote.get("source")
                    and case.case_id and case.case_id == remote.get("case_id")
                    and case.run_dir and case.run_dir == remote.get("run_dir")
                    and corroborates_pool_finish(conn, row, metadata, remote)):
                return None
    elif previous and status_at and status_at < (utc_stamp(previous.get("status_at")) or ""):
        return None

    next_status = current if unchanged else status
    evidence = {
        "pool_path": remote.get("pool_path"), "status": raw_status, "observed_at": observed_at,
        "case_id": remote.get("case_id"), "run_dir": remote.get("run_dir"),
        "status_at": status_at, "started_at": started_at, "job_id": job_id, "job_state": job_state,
        "source": remote.get("source"), "evidence": remote.get("evidence"),
        "evidence_kind": remote.get("evidence_kind"), "stderr_log": remote.get("stderr_log"),
        "attempt_id": attempt,
    }
    token = remote.get("_site_token")
    if isinstance(token, str) and re.fullmatch(r"[0-9a-fA-F]{64}", token):
        evidence["_site_token"] = token
    if remote.get("submission_uid"):
        evidence.update(submission_uid=remote["submission_uid"], submitted_at=remote["submitted_at"])
        children = remote.get("dependent_job_ids")
        if isinstance(children, list) and len(children) <= 16 and all(
                isinstance(j, str) and re.fullmatch(r"[0-9]+(?:\.[A-Za-z0-9-]+)*", j) for j in children):
            evidence["dependent_job_ids"] = children
    if remote.get("status_time_source") == "updated_at":
        evidence["status_time_source"] = "updated_at"
    if status in {"SUCCESS", "INTERRUPTED", "CRASHED"}:
        if remote.get("source") in {"polaris", "pbs"} or remote.get("evidence_kind") in (
                "slurm_log_paths", "pbs_workdir", "pbs_output_paths", "pbs_receipt", "slurm_accounting"):
            finished_at = finished_at or status_at
        evidence["finished_at"] = finished_at
        if remote.get("evidence_kind") == "pbs_receipt" and type(remote.get("substate")) is int:
            evidence["substate"] = remote["substate"]
        if type(remote.get("exit_code")) is int:
            evidence["exit_code"] = remote["exit_code"]
        reason = remote.get("stop_reason")
        if isinstance(reason, str) and reason.strip():
            evidence["stop_reason"] = reason.strip()
        elif job_state in STOPPED_STEP_STATES:
            evidence["stop_reason"] = job_state
    elif status == "RUNNING" and (remote.get("source") in {"polaris", "pbs"}
                                  or remote.get("evidence_kind") in ("pbs_workdir", "pbs_output_paths")
                                  or remote.get("evidence") == "Slurm working directory"):
        evidence["started_at"] = started_at or status_at
    # A worker status timestamp can date a checkpoint, but the time of this
    # poll alone cannot make an old or undated checkpoint current.
    progress = progress_fields(remote)
    progress_at = utc_stamp(remote["progress_at"]) if "progress_at" in remote else status_at
    if (progress and progress_at and (last_confirmed is None or progress_at > last_confirmed)
            and (started_at or "") <= progress_at <= (finished_at or observed_at)):
        evidence.update(progress, progress_at=progress_at)
    elif (status == "RUNNING" and confirmed_running and not boundary and previous
          and status_at and status_at == previous.get("status_at") and "progress_at" not in remote
          and job_id == previous.get("job_id") and type(metadata.get("completed_step")) is int
          and progress.get("completed_step", -1) > metadata["completed_step"]):
        # Some pools date a running row only when the attempt starts.
        # A rising step in the same confirmed job documents advancement.
        # It says nothing about the age of any checkpoint on the row.
        evidence.update(completed_step=progress["completed_step"], progress_at=observed_at)
    return next_status, {key: value for key, value in evidence.items() if value is not None}


def _eligible_row(row: sqlite3.Row | None, case: CaseSync) -> bool:
    return (
        row is not None and row["status"] == case.status and row["updated_at"] == case.updated_at
        and (case.metadata_json is None or row["metadata_json"] == case.metadata_json)
    )


def _change(row: sqlite3.Row, status: str, evidence: dict[str, Any]) -> dict[str, Any]:
    return {"uid": row["uid"], "name": row["name"], "previous_status": row["status"], "status": status,
            "evidence": evidence.get("evidence") or evidence.get("pool_path")}


def preview_status_sync(
    plan: StatusSyncPlan,
    observations: list[dict[str, Any]],
    *,
    checked: int | None = None,
    skipped: int = 0,
    reported_active: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return status changes and observations eligible for a separate local apply."""
    now = datetime.now(timezone.utc)
    reports = (reported_active or []) if plan.source == "database" else []
    # Match both sets together so contradictory evidence cannot result in
    # either a saved status or a misleading flag for the same simulation.
    matched = _scoped_matches(plan, observations + reports)
    worker_uids = set(_scoped_matches(plan, reports)) if reports else set()
    changes, records, flags = [], [], []
    with ReadOnlyRepository(plan.database) as repo:
        rows = _project_runs(repo, plan.project_uid, plan.source)
        for uid, (case, remote) in sorted(matched.items()):
            row = rows.get(uid)
            if not _eligible_row(row, case) or (metadata := _metadata(row)) is None:
                continue
            result = _effective_observation(row, metadata, remote, now, conn=repo.conn, case=case,
                                            worker_report=uid in worker_uids)
            if result is None:
                continue
            status, evidence = result
            if uid in worker_uids:
                flags.append({"uid": uid, "name": row["name"],
                              **{key: evidence[key] for key in ("status", "observed_at", "attempt_id", "completed_step")
                                 if key in evidence}})
                continue
            records.append({
                "uid": uid,
                "row_version": _row_version(row),
                "case_id": case.case_id,
                "run_dir": case.run_dir,
                "observation": evidence,
            })
            if status != row["status"]:
                changes.append(_change(row, status, evidence))

    state, message = "unavailable", "No fresh, verifiable run status was found."
    if changes:
        state, message = "ready", "Remote status changes are ready to review."
    elif records:
        state, message = "current", "Verified remote statuses match DLite."
    elif flags:
        state, message = "unverified", "Workers reported activity without scheduler confirmation."
    unverified = plan.skipped + skipped + len(observations) - len(records)
    return {
        "state": state,
        "source": plan.source,
        "message": message,
        "checked": checked if checked is not None else len(observations),
        "matched": len(matched.keys() - worker_uids),
        "skipped": unverified,
        **({"unverified": unverified} if plan.source != "database" else {}),
        "recordable": len(records),
        "reported_active": flags,
        "changes": changes,
        "preview": {"project_uid": plan.project_uid, "database": str(plan.database),
                    "source": plan.source, "records": records}
        if records else None,
    }


def apply_status_sync(
    plan: StatusSyncPlan, preview: dict[str, Any], *, config_dir: Path | None = None,
) -> dict[str, Any]:
    """Apply a preview when exact source identity, membership and row version still agree."""
    if preview.get("project_uid") != plan.project_uid or preview.get("database") != str(plan.database):
        raise ValueError("The status preview belongs to a different project database.")
    if preview.get("source", "database") != plan.source:
        raise ValueError("Check the project again to get a preview from this status source.")
    records = preview.get("records")
    if not isinstance(records, list) or any(not isinstance(item, dict) for item in records):
        raise ValueError("The status preview has invalid records.")
    observations = [item.get("observation") for item in records]
    uid_counts = Counter(item.get("uid") for item in records if isinstance(item.get("uid"), str))
    now = datetime.now(timezone.utc)
    changes = []
    recorded = 0
    selected_status = None
    # Open an existing file only. Hold the write lock while checking project
    # membership and comparing each row with its original preview.
    with _WritableRepository(plan.database) as repo, repo.conn as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = resolve_plan(plan.project_uid, config_dir, repository=repo, source=plan.source,
                               run_uid=plan.run_uid, run_uids=plan.run_uids,
                               machine=plan.machine if plan.run_uids is not None else None)
        current_plan = next((part for part in current.parts() if part.source == plan.source), None)
        if current_plan is None or (current_plan.host, current_plan.pbs) != (plan.host, plan.pbs):
            raise ValueError("The simulation's remote status source changed. Refresh again.")
        matches = _scoped_matches(current_plan, observations)
        inferred = {p.path: p.marker_uid for p in current_plan.pools if p.marker_uid and plan.machine == "polaris"
                    and any(old.path == p.path and old.marker_uid == p.marker_uid for old in plan.pools)}
        rows = _project_runs(repo, plan.project_uid, plan.source)
        for item in records:
            uid = item.get("uid")
            if not isinstance(uid, str) or uid_counts[uid] != 1 or uid not in matches:
                continue
            case, remote = matches[uid]
            if (case.case_id, case.run_dir) != (item.get("case_id"), item.get("run_dir")):
                continue
            if any(remote.get(key) != item["observation"].get(key) for key in ("pool_path", "case_id", "run_dir")):
                continue
            row = rows.get(uid)
            if not _eligible_row(row, case) or _row_version(row) != item.get("row_version"):
                continue
            if (metadata := _metadata(row)) is None:
                continue
            result = _effective_observation(row, metadata, remote, now, conn=conn, case=case)
            if result is None:
                continue
            status, evidence = result
            # Add one verified pool link without touching any worker database
            # or changing unrelated case timestamps.
            path = evidence.get("pool_path")
            if (path in inferred and case.case_id and case.case_id == evidence.get("case_id")
                    and case.run_dir and case.run_dir == evidence.get("run_dir")):
                repo.add_artifact(entity_uid=inferred.pop(path), kind="pool_database", path=path,
                                  format="sqlite", metadata={"machine": plan.machine, "source": "datamak_pool.json"},
                                  preserve_existing=True)
            # A terminal check may omit the job. Keep its earlier ID as a
            # historical hint only, never as a verified current assignment.
            prior = metadata.get(STATUS_SYNC_OBSERVATION) or {}
            if (status == row["status"] and prior.get("local_status") == status
                    and not attempt_changed(metadata, status, evidence, status)):
                # An unchanged poll may be less detailed. Preserve the actual
                # event separately, without touching restart or freshness clocks.
                prior_time, prior_source = execution_event(status, prior)
                if run_state(status) == "running" and not any(
                    key in evidence and evidence[key] != metadata.get(key) for key in PROGRESS_FIELDS
                ):
                    evidence["unchanged_progress"] = True
                current_time, _ = execution_event(status, evidence)
                if prior_time and prior_time > (current_time or ""):
                    evidence.update(activity_at=prior_time, activity_source=prior_source)
            if (not evidence.get("job_id") and prior.get("local_status") == row["status"]
                    and not attempt_changed(metadata, row["status"], evidence, status)):
                last = prior.get("job_id") or prior.get("last_job_id")
                if last:
                    evidence["last_job_id"] = last
            if "_site_token" in evidence:
                evidence.update(machine=plan.machine, site_host=plan.host)
            elif plan.run_uids is not None:
                evidence["machine"] = plan.machine
            update = {STATUS_SYNC_OBSERVATION: {**evidence, "local_status": status}}
            if row["type"] in RUN_TYPES:
                update.update({key: evidence[key] for key in ("attempt_id", "started_at", *PROGRESS_FIELDS)
                               if key in evidence})
                if "progress_at" in evidence:
                    update["last_progress_check_utc"] = evidence["progress_at"]
                prepare_run_update(conn, row, metadata, update, status)
            metadata.update(update)
            if row["type"] in RUN_TYPES:
                record_attempt(conn, row["id"], status, metadata)
            conn.execute(
                "UPDATE entity SET status = ?, metadata_json = ?, updated_at = datetime('now') WHERE id = ?",
                (status, json.dumps(metadata, sort_keys=True), row["id"]),
            )
            if status != row["status"]:
                changes.append(_change(row, status, evidence))
            if uid == plan.run_uid:
                selected_status = status
            recorded += 1

    return {
        "state": "applied" if recorded else "unchanged",
        "source": plan.source,
        "message": "Verified statuses saved to DLite." if recorded else "The local records changed during the check. Check again.",
        "applied": len(changes),
        "recorded": recorded,
        **({"selected_status": selected_status} if plan.run_uid is not None else {}),
        "skipped": len(records) - recorded,
        "changes": changes,
    }
