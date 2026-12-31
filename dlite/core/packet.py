from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from .attempt_history import record_attempt
from .db import migrate_project_entities, write_transaction
from .project_metadata import OBSERVATION_TIMES, STATUS_SYNC_OBSERVATION, normalize_project_fields, observation, utc_stamp
from .project_read import resolve_catalog
from .repository import LiteRepository
from .restart import ATTEMPT_FIELDS, PROGRESS_FIELDS, newer_matching_progress, prepare_run_update
from .run_evidence import RUN_TYPES
from .validate import (
    PACKET_SCHEMA_VERSION, SUPPORTED_SCHEMA_VERSIONS, format_issues, has_errors, validate_packet_data,
)


# The dashboard applies observations and review decisions as a unit. Replaying
# an older sidecar must not replace the status, change the job identity or
# resurrect a disposition that a later review deliberately removed.
_REVIEW_FIELDS = {"status_review", "status_disposition"}
_OBSERVATION_FIELDS = {
    *OBSERVATION_TIMES, STATUS_SYNC_OBSERVATION, "last_status_check", "scheduler",
    "job_id", "pbs_job_id", "slurm_job_id", "last_slurm_job_id",
}


def _read_packet(path: Path) -> dict[str, Any]:
    packet = json.loads(path.read_text())
    if not isinstance(packet, dict):
        raise ValueError("Packet root must be a JSON object.")
    issues = validate_packet_data(packet)
    if has_errors(issues):
        raise ValueError(format_issues(issues).strip())
    return packet


def import_packet(repo: LiteRepository, packet_path: str | Path, *, remote: bool = False) -> str:
    """Validate and apply one complete sidecar. Return its root UID."""
    path = Path(packet_path)
    packet = _read_packet(path)
    if remote:
        for record in [*packet["entities"], *packet.get("artifacts", [])]:
            value = record.get("path")
            if value and not _absolute_or_external(value):
                raise ValueError(f"Relative path {value!r} in a remote packet needs an absolute path or URI.")

    with write_transaction(repo.conn):
        migrate_project_entities(repo.conn)
        _apply_packet(repo, packet, path.parent)
    return packet.get("root_uid") or packet["entities"][0]["uid"]


def _apply_packet(repo: LiteRepository, packet: dict[str, Any], directory: Path) -> None:
    _check_targets(repo, packet)
    protected = set()
    for entity in packet["entities"]:
        if _import_entity(repo, entity, packet["schema_version"], directory):
            protected.add(entity["uid"])
    _import_details(repo, packet, directory, protected)


def _check_project_scope(repo: LiteRepository, packet: dict[str, Any], project_uid: str) -> None:
    """A scoped import may modify only exclusive members and add new direct members."""
    if repo.project_entity_type != "project":
        raise ValueError("This legacy database needs a separate catalog-wide upgrade before a scoped import.")
    if not repo.uses_project_scoping(project_uid) and repo.conn.execute(
        "SELECT 1 FROM entity WHERE uid<>? LIMIT 1", (project_uid,)
    ).fetchone():
        raise ValueError("Review legacy project membership before adding direct links to this catalog.")
    if any(note.get("relation_id") is not None for note in packet.get("notes", [])):
        raise ValueError("Use a note on a packet entity or relation instead of a database relation ID.")
    direct = set()
    for rel in packet.get("relations", []):
        if rel["relation_type"] != "member_of":
            continue
        if rel["target_uid"] == project_uid:
            direct.add(rel["source_uid"])
        elif repo.conn.execute("SELECT 1 FROM entity WHERE uid=? AND type=?",
                               (rel["target_uid"], repo.project_entity_type)).fetchone():
            raise ValueError("This packet assigns records to another project.")
    for entity in packet["entities"]:
        uid = entity["uid"]
        if entity["type"] in {"project", "campaign"} or uid == project_uid:
            raise ValueError("Reference the registered project as an external target in the packet.")
        info = normalize_project_fields(entity.get("metadata", {}))
        if info.get("project_uid", project_uid) != project_uid:
            raise ValueError(f"Record {uid!r} names another project.")
        row = repo.conn.execute("SELECT id FROM entity WHERE uid=?", (uid,)).fetchone()
        if row is None:
            if uid not in direct:
                raise ValueError(f"New record {uid!r} needs a direct member_of link to the selected project.")
            continue
        owners = {owner for owner, in repo.conn.execute(
            """SELECT p.uid FROM relation r JOIN entity p ON p.id=r.target_entity_id
               WHERE r.source_entity_id=? AND r.relation_type='member_of' AND p.type=?""",
            (row["id"], repo.project_entity_type))}
        if owners != {project_uid}:
            raise ValueError(f"Record {uid!r} is shared or outside this project. Review its membership first.")


def import_project_packet(project_uid: str, path: Path, *, config_dir: Path | None = None,
                          dry_run: bool = False) -> dict[str, Any]:
    """Preview or import one packet against the current registered destination."""
    packet = _read_packet(path)
    source = resolve_catalog(project_uid=project_uid, config_dir=config_dir)
    if dry_run:
        with source.open() as repo:
            _check_project_scope(repo, packet, project_uid)
            _check_targets(repo, packet)
    else:
        with LiteRepository(source.database, existing_only=True) as repo, write_transaction(repo.conn):
            if resolve_catalog(project_uid=project_uid, config_dir=config_dir) != source:
                raise ValueError("The project registration changed. Review the destination again.")
            _check_project_scope(repo, packet, project_uid)
            _apply_packet(repo, packet, path.parent)
    return {"state": "preview" if dry_run else "imported", "project_uid": project_uid,
            "database": str(source.database), "root_uid": packet.get("root_uid") or packet["entities"][0]["uid"],
            "entities": len(packet["entities"])}


def _check_targets(repo: LiteRepository, packet: dict[str, Any]) -> None:
    """Check external dependencies under the same write lock as the import."""
    defined = {item["uid"] for item in packet["entities"]}
    for relation in packet.get("relations", []):
        uid = relation["target_uid"]
        if uid in defined:
            continue
        # Structural validation requires an explicit external reference.
        try:
            target = repo.get_entity(uid)
        except KeyError as exc:
            raise ValueError(f"External relation target does not exist in the database: {uid}") from exc
        expected = relation.get("metadata", {}).get("target_type")
        if expected and target["type"] != expected:
            raise ValueError(f"External target {uid!r} must be of type {expected!r}, found {target['type']!r}.")


def _keep_observation(previous: dict, incoming: dict, old_status: str, status: str) -> bool:
    if STATUS_SYNC_OBSERVATION in previous or _REVIEW_FIELDS.intersection(previous):
        return True
    preliminary = {"unknown", "planned", "prepared"}
    if status.strip().casefold() in preliminary and old_status.strip().casefold() not in preliminary:
        return True
    if not _OBSERVATION_FIELDS.intersection(previous):
        return False
    prior_time = observation(previous, status=old_status)
    stamp = observation(incoming, status=status)
    if "last_progress_check_utc" in incoming:
        # A progress check cannot make a separately dated scheduler record newer.
        scheduler = {k: v for k, v in incoming.items() if k != "last_progress_check_utc"}
        stamp = observation(scheduler, status=status) or stamp
    if prior_time:
        return (stamp or "") <= prior_time
    return status.strip().casefold() in preliminary and not stamp


def _merge_observation(
    repo: LiteRepository, old: sqlite3.Row, previous: dict, incoming: dict, status: str,
) -> tuple[str, bool]:
    """Reconcile status and restart evidence before the ordinary metadata merge."""
    is_run = old["type"] in RUN_TYPES
    if _keep_observation(previous, incoming, old["status"], status):
        progress = newer_matching_progress(previous, incoming, old["status"], status) if is_run else None
        for key in _OBSERVATION_FIELDS | _REVIEW_FIELDS:
            incoming.pop(key, None)
        if not is_run:
            return old["status"], False
        for key in (ATTEMPT_FIELDS - PROGRESS_FIELDS if progress else ATTEMPT_FIELDS):
            incoming.pop(key, None)
        if not progress:
            return old["status"], True
        incoming["last_progress_check_utc"] = progress
        status = old["status"]
    elif status.strip().casefold() == "unknown":
        status = old["status"]
    if not is_run:
        return status, False

    # A fresh status check can carry old checkpoint evidence.
    protected = False
    if "last_progress_check_utc" in incoming:
        stamp = utc_stamp(incoming["last_progress_check_utc"])
        prior = utc_stamp(previous.get("last_progress_check_utc")) or observation(previous, status=old["status"])
        if not stamp or (prior and stamp <= prior):
            protected = True
            # A stale checkpoint's attempt ID can otherwise displace the current
            # attempt even after its path and step have been rejected.
            stale_fields = ATTEMPT_FIELDS if PROGRESS_FIELDS.intersection(incoming) else {"last_progress_check_utc"}
            for key in stale_fields:
                incoming.pop(key, None)
    prepare_run_update(repo.conn, old, previous, incoming, status)
    if STATUS_SYNC_OBSERVATION in previous and PROGRESS_FIELDS.intersection(incoming):
        # A matching sidecar can advance a monitored attempt between polls.
        record_attempt(repo.conn, old["id"], status, {**previous, **incoming})
    return status, protected


def _import_entity(repo: LiteRepository, entity: dict[str, Any], version: int, packet_dir: Path) -> bool:
    """Apply the entity and signal whether matching restart details are protected."""
    uid, kind = entity["uid"], entity["type"]
    if version == 1 and kind == "project":
        kind = "project_group"
    elif kind == "campaign":
        kind = "project"
    path = _resolve_path(entity["path"], packet_dir) if entity.get("path") else None
    status = entity.get("status") or "unknown"
    scientific = entity.get("scientific_status") or "candidate"
    description = entity.get("description") or ""
    metadata = normalize_project_fields(entity.get("metadata", {}))
    protected = False
    old = repo.conn.execute("SELECT * FROM entity WHERE uid=?", (uid,)).fetchone()
    if old is not None:
        if old["type"] != kind:
            raise ValueError(f"UID {uid!r} already identifies a {old['type']!r}, cannot import as {kind!r}.")
        if old["path"] and path and old["path"] != path:
            raise ValueError(f"UID {uid!r} has conflicting paths {old['path']!r} and {path!r}.")
        path = path or old["path"]
        description = description or old["description"]
        previous = json.loads(old["metadata_json"])
        if not isinstance(previous, dict):
            raise ValueError(f"Stored metadata for {uid!r} must be an object.")
        status, protected = _merge_observation(repo, old, previous, metadata, status)
        metadata = {**previous, **metadata}
        if scientific.strip().casefold() in {"candidate", "unknown"}:
            scientific = old["scientific_status"]
        elif old["scientific_status"].strip().casefold() not in {"candidate", "unknown", scientific.strip().casefold()}:
            raise ValueError(f"UID {uid!r} has conflicting scientific status "
                             f"{old['scientific_status']!r} and {scientific!r}.")
    repo.upsert_entity(uid=uid, type=kind, name=entity["name"], path=path, status=status,
                       scientific_status=scientific, description=description, metadata=metadata)
    return protected


def _restart_detail(name: str) -> bool:
    name = name.casefold()
    return "restart" in name or "checkpoint" in name or name in PROGRESS_FIELDS


def _import_details(repo: LiteRepository, packet: dict[str, Any], packet_dir: Path, protected: set[str]) -> None:
    for relation in packet.get("relations", []):
        relation_id = repo.add_relation(
            source_uid=relation["source_uid"],
            relation_type=relation["relation_type"],
            target_uid=relation["target_uid"],
            note=relation.get("note", ""),
            metadata=relation.get("metadata", {}),
            preserve_existing=relation["source_uid"] in protected and _restart_detail(relation["relation_type"]),
        )
        if relation.get("note_markdown"):
            repo.add_note(
                relation_id=relation_id,
                note_type=relation.get("note_type", "comment"),
                author=relation.get("author", ""),
                markdown_text=relation["note_markdown"],
            )

    for artifact in packet.get("artifacts", []):
        repo.add_artifact(
            entity_uid=artifact["entity_uid"],
            kind=artifact["kind"],
            path=_resolve_path(artifact["path"], packet_dir),
            format=artifact.get("format"),
            description=artifact.get("description", ""),
            metadata=artifact.get("metadata", {}),
            preserve_existing=artifact["entity_uid"] in protected and _restart_detail(artifact["kind"]),
        )

    for metric in packet.get("metrics", []):
        repo.add_metric(
            entity_uid=metric["entity_uid"],
            name=metric["name"],
            value=metric.get("value"),
            unit=metric.get("unit"),
            context=metric.get("context", {}),
            preserve_existing=metric["entity_uid"] in protected and _restart_detail(metric["name"]),
        )

    for note in packet.get("notes", []):
        repo.add_note(
            entity_uid=note.get("entity_uid"),
            relation_id=note.get("relation_id"),
            note_type=note.get("note_type", "comment"),
            author=note.get("author", ""),
            markdown_text=note["markdown_text"],
        )


def _resolve_path(path: str, base_dir: Path) -> str:
    if _absolute_or_external(path):
        return path
    return str((base_dir / path).resolve())


def _absolute_or_external(path: str) -> bool:
    return path.startswith(("/", "$")) or bool(re.match(r"^[a-zA-Z][\w.+-]*:|^[^/]+:/", path))
