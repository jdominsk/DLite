"""Project-side identity for a prepared allocation, independent of worker status."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path, PurePosixPath
from typing import Callable

from .db import write_transaction
from .project_metadata import utc_stamp
from .repository import LiteRepository, ReadOnlyRepository
from .run_evidence import POOL_TYPES, RUN_TYPES, entity_location, object_json
from dlite.tools.dlite_submit import SITES


@dataclass(frozen=True)
class PreparedJob:
    machine: str
    scheduler: str
    project_uid: str
    target_uid: str
    target_kind: str
    root: str
    prepared_at: str

    def target(self) -> dict:
        return {key: value for key, value in asdict(self).items()
                if key in {"target_uid", "target_kind", "root", "prepared_at"}}


def _identity(row, project_uid: str) -> tuple[str, ...]:
    info = object_json(row["metadata_json"])
    machine, root = entity_location(row, info, catalog=True)
    if machine not in SITES or not root or root == "/" or "\x00" in root:
        raise ValueError("The job needs a supported machine and an absolute remote directory in the catalog.")
    if row["type"] in POOL_TYPES:
        kind = "pool"
        if PurePosixPath(root).suffix in (".db", ".sqlite", ".sqlite3"):
            root = str(PurePosixPath(root).parent)
    elif row["type"] in RUN_TYPES | {"job"}:
        if info.get("parent_pool_uid") or info.get("pool_uid"):
            raise ValueError("Register the parent pool for this worker case.")
        kind = "simulation"
        if PurePosixPath(root).suffix in (".in", ".toml"):
            root = str(PurePosixPath(root).parent)
    else:
        raise ValueError("Select a simulation, job or pool.")
    if root == "/" or info.get("project_uid", project_uid) != project_uid:
        raise ValueError("The registered root or project identity is inconsistent.")
    return machine, SITES[machine], project_uid, row["uid"], kind, root


def _events(repo, project_uid):
    return repo.conn.execute(
        """SELECT e.uid, e.type, e.path, e.metadata_json, v.id AS event_id, v.metadata_json AS preparation
           FROM event v JOIN entity e ON e.id=v.entity_id
           JOIN relation r ON r.source_entity_id=e.id AND r.relation_type='member_of'
           JOIN entity p ON p.id=r.target_entity_id
           WHERE v.event_type='job_prepared' AND p.type=? AND p.uid=?
           AND NOT EXISTS (SELECT 1 FROM relation m JOIN entity parent ON parent.id=m.target_entity_id
               WHERE m.source_entity_id=e.id AND m.relation_type='member_of'
               AND parent.type IN ('pool','simulation_pool'))""",
        (repo.project_entity_type, project_uid))


def registered_preparations(repo, project_uid: str) -> tuple[PreparedJob, ...]:
    """Only return targets still in this project at their registered address."""
    jobs = {}
    for row in _events(repo, project_uid):
        data = object_json(row["preparation"])
        stamp = utc_stamp(data.get("prepared_at"))
        if not stamp:
            continue
        try:
            job = PreparedJob(*_identity(row, project_uid), stamp)
        except ValueError:
            continue
        if all(data.get(k) == v for k, v in asdict(job).items()):
            jobs[job.target_uid] = job
    return tuple(jobs.values())


def _target(repo, project_uid, uid, kind):
    row = repo.get_entity(uid)
    if not repo.entity_in_project(row["id"], project_uid):
        raise ValueError("The target must be a direct member of the registered project.")
    identity = _identity(row, project_uid)
    if identity[4] != kind:
        raise ValueError("The target type does not match its catalog record.")
    if kind == "simulation" and repo.conn.execute(
        """SELECT 1 FROM relation r JOIN entity p ON p.id=r.target_entity_id
           WHERE r.source_entity_id=? AND r.relation_type='member_of' AND p.type IN ('pool','simulation_pool')""",
        (row["id"],)).fetchone():
        raise ValueError("Register the parent pool for this worker case.")
    return row, identity


def prepare_job(database: Path, project_uid: str, uid: str, kind: str,
                register_site: Callable[[PreparedJob], str], *, dry_run=False) -> PreparedJob:
    """Commit centrally first. A retry after an SSH failure reuses the same preparation."""
    with ReadOnlyRepository(database) as repo:
        _, identity = _target(repo, project_uid, uid, kind)
        existing = next((p for p in registered_preparations(repo, project_uid) if p.target_uid == uid), None)
    job = existing or PreparedJob(*identity, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    if dry_run:
        return job
    with LiteRepository(database) as repo, write_transaction(repo.conn):
        row, current = _target(repo, project_uid, uid, kind)
        if current != identity:
            raise ValueError("The target changed during preparation. Reload the catalog.")
        saved = next((p for p in registered_preparations(repo, project_uid) if p.target_uid == uid), None)
        if saved:
            job = saved
        else:
            repo.conn.execute(
                """INSERT INTO event(entity_id,event_type,status,metadata_json)
                   VALUES (?,'job_prepared','prepared',?)""",
                (row["id"], json.dumps(asdict(job), sort_keys=True)))
    try:
        if register_site(job) != job.prepared_at:
            raise ValueError("The site returned a different preparation time.")
    except (ValueError, OSError) as error:
        raise ValueError(f"Recorded centrally. Site registration is unconfirmed. Retry prepare-job before submission. {error}") from error
    return job


def save_preparation_checks(database: Path, project_uid: str, jobs: tuple[PreparedJob, ...], results: list[dict]):
    """Store the latest job-level check without assigning an allocation state to any worker."""
    planned = {p.target_uid: p for p in jobs}
    replies = {item["target_uid"]: item for item in results}
    if len(replies) != len(results) or replies.keys() != planned.keys():
        raise ValueError("The site returned a different set of prepared targets.")
    with LiteRepository(database) as repo, write_transaction(repo.conn):
        current = {p.target_uid: p for p in registered_preparations(repo, project_uid)}
        for row in _events(repo, project_uid):
            job = planned.get(row["uid"])
            if not job or current.get(job.target_uid) != job:
                continue
            metadata = object_json(row["preparation"])
            if any(metadata.get(k) != v for k, v in asdict(job).items()):
                continue
            reply = replies[job.target_uid]
            previous = metadata.get("last_check", {})
            previous_at = utc_stamp(previous.get("observed_at")) if isinstance(previous, dict) else None
            if (not reply.get("registered") or reply == previous
                    or (previous_at and (utc_stamp(reply.get("observed_at")) or "") < previous_at)):
                continue
            metadata["last_check"] = reply
            repo.conn.execute("UPDATE event SET metadata_json=? WHERE id=?",
                              (json.dumps(metadata, sort_keys=True), row["event_id"]))
