"""Save explicit review decisions for registered simulations."""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

if __package__:
    from .snapshot import (POOL_TYPES, RUN_TYPES, has_recorded_activity, linked_pool_runs, pool_review_version,
                           recorded_job_id, review_version, run_presentation, simulation_summary, stale_activity)
    from .status_sync_apply import _WritableRepository, _metadata
    from .status_sync_plan import registered_project
else:
    from snapshot import (POOL_TYPES, RUN_TYPES, has_recorded_activity, linked_pool_runs, pool_review_version,
                          recorded_job_id, review_version, run_presentation, simulation_summary, stale_activity)
    from status_sync_apply import _WritableRepository, _metadata
    from status_sync_plan import registered_project


@contextmanager
def _review_catalog(project_uid: str, database_path: str, config_dir: Path | None):
    _, database = registered_project(project_uid, config_dir)
    if Path(database_path).expanduser().resolve() != database:
        raise ValueError("The project database changed. Refresh and try again.")
    with _WritableRepository(database) as repo, repo.conn as conn:
        conn.execute("BEGIN IMMEDIATE")
        if registered_project(project_uid, config_dir)[1] != database:
            raise ValueError("The project database changed. Refresh and try again.")
        if repo.get_entity(project_uid)["type"] != repo.project_entity_type:
            raise ValueError("The selected project is unavailable.")
        yield repo


def _save_decision(repo: _WritableRepository, row: sqlite3.Row, now: datetime, decision: str, note: str) -> None:
    metadata = _metadata(row)
    if metadata is None:
        raise ValueError("The simulation metadata could not be read.")
    status = row["status"]
    state, disposition = run_presentation(status, metadata)
    timestamp = now.isoformat(timespec="seconds")
    if decision == "reopen":
        if disposition is None or "status_disposition" not in metadata:
            raise ValueError("This simulation has no dismissal to reopen.")
        metadata.pop("status_disposition")
        review = metadata.get("status_review")
        metadata["status_review"] = {**(review if isinstance(review, dict) else {}),
                                     "decision": disposition, "reopened_at": timestamp}
    else:
        if state == "completed":
            raise ValueError("The simulation is already completed.")
        if has_recorded_activity(status, metadata) and not stale_activity(row, metadata, now):
            raise ValueError("The simulation has current recorded activity.")
        metadata["status_disposition"] = decision
        metadata["status_review"] = {"decision": decision, "status": status,
                                     "job_id": recorded_job_id(metadata, status), "reviewed_at": timestamp,
                                     "note": note.strip()}
    repo.conn.execute("UPDATE entity SET metadata_json = ? WHERE id = ?",
                      (json.dumps(metadata, sort_keys=True), row["id"]))


def save_run_review(
    project_uid: str, run_uid: str, database_path: str, version: str,
    decision: str, note: str, *, config_dir: Path | None = None,
) -> None:
    if decision not in {"accepted_failure", "put_aside", "reopen"}:
        raise ValueError("Unknown simulation review decision.")
    if len(note) > 2000:
        raise ValueError("Keep the review note within 2,000 characters.")
    with _review_catalog(project_uid, database_path, config_dir) as repo:
        row = next((row for row in repo.list_entities(project_uid=project_uid)
                    if row["uid"] == run_uid and row["type"] in RUN_TYPES), None)
        if row is None or review_version(row) != version:
            raise ValueError("The simulation changed. Refresh and review its current status.")
        _save_decision(repo, row, datetime.now(timezone.utc), decision, note)


def save_pool_review(
    project_uid: str, pool_uid: str, database_path: str, version: str,
    decision: str, note: str, *, config_dir: Path | None = None,
) -> int:
    if decision not in {"accepted_failure", "put_aside"}:
        raise ValueError("Choose a pool dismissal reason.")
    if len(note) > 2000:
        raise ValueError("Keep the review note within 2,000 characters.")
    with _review_catalog(project_uid, database_path, config_dir) as repo:
        rows = repo.list_entities(project_uid=project_uid)
        pool = next((row for row in rows if row["uid"] == pool_uid and row["type"] in POOL_TYPES), None)
        if pool is None:
            raise ValueError("The pool is unavailable in the selected project.")
        runs = [row for row in rows if row["type"] in RUN_TYPES]
        members = linked_pool_runs(repo, runs, {pool["id"]}).get(pool["id"], [])
        now = datetime.now(timezone.utc)
        summaries = []
        for row in members:
            metadata = _metadata(row)
            if metadata is None:
                raise ValueError("Pool member metadata could not be read.")
            summaries.append(simulation_summary(row, None, metadata, now))
        if pool_review_version(summaries) != version:
            raise ValueError("The pool membership or status changed. Refresh and review the pool.")
        targets = [row for row, summary in zip(members, summaries) if summary["can_dismiss"]]
        if not targets:
            raise ValueError("This pool has no eligible simulations to dismiss.")
        for row in targets:
            _save_decision(repo, row, now, decision, note)
        return len(targets)
