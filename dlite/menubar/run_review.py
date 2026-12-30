"""Save explicit review decisions for registered simulations."""
from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from dlite.core.run_evidence import current_attempt_metadata, current_job_id, recorded_job_id

if __package__:
    from .snapshot import (POOL_TYPES, RUN_TYPES, linked_pool_runs, pool_review_version,
                           review_version, run_observations, simulation_summary)
    from .status_sync_apply import _WritableRepository, _metadata
    from .status_sync_plan import registered_project
else:
    from snapshot import (POOL_TYPES, RUN_TYPES, linked_pool_runs, pool_review_version,
                          review_version, run_observations, simulation_summary)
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


@dataclass
class _Review:
    row: sqlite3.Row
    metadata: dict
    summary: dict


def _reviews(repo: _WritableRepository, rows: list[sqlite3.Row], now: datetime) -> list[_Review]:
    # A timing event can arrive without changing the row version. Recheck under the write lock.
    info = {}
    for row in rows:
        metadata = _metadata(row)
        if metadata is None:
            raise ValueError("The simulation metadata could not be read.")
        info[row["id"]] = metadata
    observations = run_observations(repo, rows, info)
    reviews = []
    for row in rows:
        metadata = info[row["id"]]
        summary = simulation_summary(row, None, metadata, now, observed_at=observations[row["id"]])
        reviews.append(_Review(row, metadata, summary))
    return reviews


def _save_decision(repo: _WritableRepository, item: _Review, now: datetime, decision: str, note: str) -> None:
    row, metadata, summary = item.row, item.metadata, item.summary
    status = row["status"]
    timestamp = now.isoformat(timespec="seconds")
    if decision == "reopen":
        if not summary["can_reopen"]:
            raise ValueError("This simulation has no dismissal to reopen.")
        metadata.pop("status_disposition")
        review = metadata.get("status_review")
        metadata["status_review"] = {**(review if isinstance(review, dict) else {}),
                                     "decision": summary["disposition"], "reopened_at": timestamp}
    else:
        if summary["state"] == "completed":
            raise ValueError("The simulation is already completed.")
        if not summary["can_dismiss"]:
            raise ValueError("The simulation has current recorded activity.")
        metadata["status_disposition"] = decision
        current = current_attempt_metadata(metadata)
        metadata["status_review"] = {"decision": decision, "status": status,
                                     "current_job_id": current_job_id(current, status),
                                     "job_id": recorded_job_id(current, status), "reviewed_at": timestamp,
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
        now = datetime.now(timezone.utc)
        item, = _reviews(repo, [row], now)
        _save_decision(repo, item, now, decision, note)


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
        reviews = _reviews(repo, members, now)
        if pool_review_version([item.summary for item in reviews]) != version:
            raise ValueError("The pool membership or status changed. Refresh and review the pool.")
        targets = [item for item in reviews if item.summary["can_dismiss"]]
        if not targets:
            raise ValueError("This pool has no eligible simulations to dismiss.")
        for item in targets:
            _save_decision(repo, item, now, decision, note)
        return len(targets)
