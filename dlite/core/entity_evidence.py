"""Compact project-scoped catalog evidence. Referenced files are never opened."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .agent_read import MAX_RESPONSE_BYTES, PAGE_SIZE, check_cursor, compact_uid, run_activity
from .attempt_history import attempt_history, progress_fields
from .project_metadata import STATUS_SYNC_OBSERVATION, latest, observation, utc_stamp
from .project_read import CatalogSource
from .repository import ReadOnlyRepository
from .run_evidence import RUN_TYPES, archive_destination, object_json, recorded_job_id, run_archive_evidence
from .timing_evidence import recovered_checks


TOPICS = ("failure", "archive", "restart", "files", "lineage")


def _artifacts(repo: ReadOnlyRepository, entity_id: int, topic: str, cursor: int) -> list[dict]:
    kinds = {
        "failure": "lower(kind) GLOB '*_log' OR lower(kind) IN ('log', 'stderr', 'stdout', 'log_file')",
        "restart": "lower(kind) LIKE '%restart%' OR lower(kind) LIKE '%checkpoint%'",
        "files": "kind NOT GLOB '*_directory' AND kind NOT GLOB '*_root'",
    }
    rows = repo.conn.execute(
        f"""SELECT kind, path, metadata_json FROM artifact
            WHERE entity_id=? AND path<>'' AND ({kinds[topic]})
            ORDER BY kind, path LIMIT ? OFFSET ?""",
        (entity_id, PAGE_SIZE + 1, cursor),
    )
    items = []
    for row in rows:
        item = {"kind": row["kind"], "path": row["path"]}
        if row["kind"].startswith("planned_") or object_json(row["metadata_json"]).get("planned") is True:
            item["planned"] = True
        items.append(item)
    return items


def _lineage(repo: ReadOnlyRepository, row: sqlite3.Row, project: str | None, cursor: int) -> list[dict]:
    scope, params = repo.project_scope_sql(project)
    links = repo.conn.execute(
        f"""SELECT link.source_entity_id, link.relation_type, e.uid
            FROM relation link
            JOIN entity e ON e.id = CASE WHEN link.source_entity_id=?
                THEN link.target_entity_id ELSE link.source_entity_id END
            WHERE (link.source_entity_id=? OR link.target_entity_id=?)
                AND link.relation_type<>'member_of' {scope}
            ORDER BY link.id LIMIT ? OFFSET ?""",
        (row["id"], row["id"], row["id"], *params, PAGE_SIZE + 1, cursor),
    )
    items = []
    for link in links:
        outgoing = link["source_entity_id"] == row["id"]
        items.append({
            "source_uid": row["uid"] if outgoing else link["uid"],
            "relation_type": link["relation_type"],
            "target_uid": link["uid"] if outgoing else row["uid"],
        })
    return items


def _archives(
    repo: ReadOnlyRepository, row: sqlite3.Row, metadata: dict, project: str | None, cursor: int,
) -> list[dict]:
    scope, params = repo.project_scope_sql(project)
    links = repo.conn.execute(
        f"""SELECT link.metadata_json AS relation_json, e.uid, e.type, e.path, e.status, e.metadata_json
            FROM relation link JOIN entity e ON e.id=link.target_entity_id
            WHERE link.source_entity_id=? AND link.relation_type='archived_in'
                AND e.type IN ('hpss_archive_collection', 'hpss_archive_revision') {scope}
            ORDER BY e.id DESC LIMIT ? OFFSET ?""",
        (row["id"], *params, PAGE_SIZE + 1, cursor),
    )
    # A relation may override the archived path. Look up supporting artifacts
    # for this page together, without scanning every artifact in the catalog.
    candidates = []
    for link in links:
        relation = object_json(link["relation_json"])
        candidates.append((link, relation, archive_destination(relation, link["path"])))
    if not candidates:
        return []
    paths = [path for _, _, path in candidates]
    artifacts = {
        path: object_json(raw) for path, raw in repo.conn.execute(
            f"""SELECT path, metadata_json FROM artifact WHERE entity_id=?
                AND kind='hpss_archive_directory' AND path IN ({','.join('?' for _ in paths)})""",
            (row["id"], *paths),
        )
    }
    items = []
    for link, relation, path in candidates:
        archive = object_json(link["metadata_json"])
        _, state, detail = run_archive_evidence(
            row, metadata, relation, archive, artifacts.get(path, {}), link["type"],
            archive_status=link["status"], archive_path=path,
        )
        excluded = archive.get("exclude_restart_files")
        items.append({
            "archive_uid": link["uid"], "archive_path": path, "archive_state": state, "archive_detail": detail,
            "archive_status": link["status"],
            "exclude_restart_files": excluded if isinstance(excluded, bool) else None,
            "recorded_at": latest([utc_stamp(value) for value in (
                relation.get("archive_recorded_at_utc"), archive.get("archive_recorded_at_utc"),
                archive.get("verification_completed_at_utc"),
            )]),
        })
    return items


def entity_evidence(
    source: CatalogSource, entity_uid: str, topic: str, *, cursor: int = 0, now: datetime | None = None,
) -> dict[str, Any]:
    """Read one page of direct evidence, filtered before pagination."""
    project_uid = compact_uid(source)
    check_cursor(cursor)
    if topic not in TOPICS:
        raise ValueError(f"Unknown evidence topic {topic!r}.")
    with source.open() as repo:
        project = project_uid if repo.uses_project_scoping(project_uid) else None
        scope, params = repo.project_scope_sql(project)
        row = repo.conn.execute(
            f"""SELECT e.id, e.type, e.uid, e.status, e.path, e.metadata_json
                FROM entity e WHERE e.uid=? {scope}""", (entity_uid, *params),
        ).fetchone()
        if row is None:
            raise ValueError(f"Unknown entity in project {project_uid!r}: {entity_uid!r}")
        metadata = object_json(row["metadata_json"])
        result: dict[str, Any] = {
            "project_uid": project_uid, "entity_uid": row["uid"], "topic": topic, "status": row["status"],
            "scope": "direct" if project else "legacy",
            "source": "catalog", "observed_at": observation(metadata, status=row["status"]), "live_checked": False,
        }
        if topic == "lineage":
            items = _lineage(repo, row, project, cursor)
        elif topic == "archive":
            items = _archives(repo, row, metadata, project, cursor)
        else:
            items = _artifacts(repo, row["id"], topic, cursor)
            if topic == "failure":
                result.update(job_id=recorded_job_id(metadata, row["status"]), cause=None)
            elif topic == "restart":
                key = row["id"]
                checks = recovered_checks(repo.conn, {key: row}, {key: metadata}) if row["type"] in RUN_TYPES else {}
                result.update(run_activity(row, metadata, now or datetime.now(timezone.utc), worker_check=checks.get(key)))
                result.update(checkpoint_path=None, saved_step=None)
                result.update(progress_fields(metadata))
        result["items"] = items[:PAGE_SIZE]
        result["next_cursor"] = cursor + PAGE_SIZE if len(items) > PAGE_SIZE else None
        if topic == "restart" and not cursor and STATUS_SYNC_OBSERVATION in metadata:
            # Reserve room for the current checkpoint and the normal artifact
            # page. A long historical path must not make the current read fail.
            attempts = attempt_history(repo.conn, row["id"], limit=6)
            if attempts:
                header = {**result, "attempts": [], "attempts_omitted": True}
                budget = MAX_RESPONSE_BYTES - len(json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode())
                if budget >= 0:
                    result["attempts"] = []
                    for item in attempts[:5]:
                        budget -= len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode()) + 1
                        if budget < 0:
                            break
                        result["attempts"].append(item)
                    if len(result["attempts"]) < len(attempts):
                        result["attempts_omitted"] = True
        return result
