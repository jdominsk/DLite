from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .db import migrate_project_entities, write_transaction
from .project_metadata import OBSERVATION_TIMES, STATUS_SYNC_OBSERVATION, normalize_project_fields, observation
from .repository import LiteRepository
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


def import_packet(repo: LiteRepository, packet_path: str | Path, *, remote: bool = False) -> str:
    """Validate and apply one complete sidecar. Return its root UID."""
    path = Path(packet_path)
    packet = json.loads(path.read_text())
    if not isinstance(packet, dict):
        raise ValueError("Packet root must be a JSON object.")
    issues = validate_packet_data(packet)
    if has_errors(issues):
        raise ValueError(format_issues(issues).strip())
    if remote:
        for record in [*packet["entities"], *packet.get("artifacts", [])]:
            value = record.get("path")
            if value and not _absolute_or_external(value):
                raise ValueError(f"Relative path {value!r} in a remote packet needs an absolute path or URI.")

    with write_transaction(repo.conn):
        migrate_project_entities(repo.conn)
        _check_targets(repo, packet)
        for entity in packet["entities"]:
            _import_entity(repo, entity, packet["schema_version"], path.parent)
        _import_details(repo, packet, path.parent)
    return packet.get("root_uid") or packet["entities"][0]["uid"]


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
    old_status, status = old_status.strip().casefold(), status.strip().casefold()
    if status in {"unknown", "planned", "prepared"} and old_status not in {"unknown", "planned", "prepared"}:
        return True
    if not _OBSERVATION_FIELDS.intersection(previous):
        return False
    prior_time = observation(previous)
    if prior_time:
        return (observation(incoming) or "") <= prior_time
    return status in {"unknown", "planned", "prepared"} and not observation(incoming)


def _import_entity(repo: LiteRepository, entity: dict[str, Any], version: int, packet_dir: Path) -> None:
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
        if _keep_observation(previous, metadata, old["status"], status):
            status = old["status"]
            for key in _OBSERVATION_FIELDS | _REVIEW_FIELDS:
                metadata.pop(key, None)
        elif status.strip().casefold() == "unknown":
            status = old["status"]
        metadata = {**previous, **metadata}
        if scientific.strip().casefold() in {"candidate", "unknown"}:
            scientific = old["scientific_status"]
        elif old["scientific_status"].strip().casefold() not in {"candidate", "unknown", scientific.strip().casefold()}:
            raise ValueError(f"UID {uid!r} has conflicting scientific status "
                             f"{old['scientific_status']!r} and {scientific!r}.")
    repo.upsert_entity(uid=uid, type=kind, name=entity["name"], path=path, status=status,
                       scientific_status=scientific, description=description, metadata=metadata)


def _import_details(repo: LiteRepository, packet: dict[str, Any], packet_dir: Path) -> None:
    for relation in packet.get("relations", []):
        relation_id = repo.add_relation(
            source_uid=relation["source_uid"],
            relation_type=relation["relation_type"],
            target_uid=relation["target_uid"],
            note=relation.get("note", ""),
            metadata=relation.get("metadata", {}),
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
        )

    for metric in packet.get("metrics", []):
        repo.add_metric(
            entity_uid=metric["entity_uid"],
            name=metric["name"],
            value=metric.get("value"),
            unit=metric.get("unit"),
            context=metric.get("context", {}),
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
