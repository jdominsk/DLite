from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .project_metadata import normalize_project_fields
from .repository import LiteRepository


@dataclass(frozen=True)
class EntityRef:
    uid: str
    name: str
    type: str
    status: str = ""
    scientific_status: str = ""


@dataclass(frozen=True)
class RecentNote:
    note_type: str
    markdown_text: str
    created_at: str
    entity: EntityRef | None = None


@dataclass(frozen=True)
class AttentionItem:
    key: str
    label: str
    count: int
    sample_entities: list[EntityRef] = field(default_factory=list)


@dataclass(frozen=True)
class ProjectStatus:
    project: EntityRef | None
    entity_total: int
    counts_by_type: dict[str, int]
    counts_by_status: dict[str, int]
    counts_by_scientific_status: dict[str, int]
    note_counts: dict[str, int]
    attention: list[AttentionItem]
    recent_notes: list[RecentNote]


def resolve_database_path(path: str | Path) -> Path:
    """Resolve either a Lite SQLite path or a project profile JSON path."""
    candidate = Path(path).expanduser()
    if candidate.suffix.lower() != ".json":
        return candidate

    data = json.loads(candidate.read_text())
    database = data.get("database")
    if not isinstance(database, str) or not database:
        raise ValueError(f"Project profile does not define a database path: {candidate}")
    db_path = Path(database).expanduser()
    if db_path.is_absolute():
        return db_path
    return (candidate.parent / db_path).resolve()


def build_project_status(
    repo: LiteRepository,
    *,
    project_uid: str | None = None,
    sample_limit: int = 6,
    recent_limit: int = 8,
) -> ProjectStatus:
    project = _load_project(repo, project_uid)
    scope_uid = project_uid
    if project_uid and not repo.uses_project_scoping(project_uid):
        scope_uid = None
    counts_by_type = _count_by(repo, "type", scope_uid)
    counts_by_status = _count_by(repo, "status", scope_uid)
    counts_by_scientific_status = _count_by(repo, "scientific_status", scope_uid)
    note_counts = _note_counts(repo, scope_uid)
    entity_total = sum(counts_by_type.values())

    missing_marker_count, missing_marker_entities = _pools_missing_datamak_marker(repo, sample_limit, scope_uid)
    disconnected_count, disconnected_entities = _disconnected_entities(repo, sample_limit, scope_uid)
    figure_warning_count, figure_warning_entities = _figures_with_warnings(repo, sample_limit, scope_uid)
    discovered_count, discovered_entities = _discovered_entities(repo, sample_limit, scope_uid)

    attention = [
        AttentionItem(
            key="warnings",
            label="Warnings to review",
            count=note_counts.get("warning", 0),
            sample_entities=_entities_with_note_type(repo, "warning", sample_limit, scope_uid),
        ),
        AttentionItem(
            key="todos",
            label="Open metadata tasks",
            count=note_counts.get("todo", 0),
            sample_entities=_entities_with_note_type(repo, "todo", sample_limit, scope_uid),
        ),
        AttentionItem(
            key="missing_datamak_marker",
            label="Pools missing Datamak receipt",
            count=missing_marker_count,
            sample_entities=missing_marker_entities,
        ),
        AttentionItem(
            key="disconnected",
            label="Objects without dependency links",
            count=disconnected_count,
            sample_entities=disconnected_entities,
        ),
        AttentionItem(
            key="figure_warnings",
            label="Figures needing verification",
            count=figure_warning_count,
            sample_entities=figure_warning_entities,
        ),
        AttentionItem(
            key="discovered_candidates",
            label="Auto-discovered folders to curate",
            count=discovered_count,
            sample_entities=discovered_entities,
        ),
    ]

    return ProjectStatus(
        project=project,
        entity_total=entity_total,
        counts_by_type=counts_by_type,
        counts_by_status=counts_by_status,
        counts_by_scientific_status=counts_by_scientific_status,
        note_counts=note_counts,
        attention=attention,
        recent_notes=_recent_notes(repo, recent_limit, scope_uid),
    )


def build_project_status_from_path(path: str | Path) -> ProjectStatus:
    source_path = Path(path).expanduser()
    project_uid: str | None = None
    if source_path.suffix.lower() == ".json":
        data = json.loads(source_path.read_text())
        value = normalize_project_fields(data).get("project_uid")
        project_uid = value if isinstance(value, str) and value else None
    db_path = resolve_database_path(source_path)
    with LiteRepository(db_path) as repo:
        return build_project_status(repo, project_uid=project_uid)


def format_project_status(status: ProjectStatus) -> str:
    project_name = status.project.name if status.project else "Unspecified project"
    lines = [
        f"Project status: {project_name}",
        f"Entities: {status.entity_total}",
        "",
        "Entity types:",
    ]
    lines.extend(f"  {key}: {value}" for key, value in sorted(status.counts_by_type.items()))
    lines.append("")
    lines.append("Operational status:")
    lines.extend(f"  {key}: {value}" for key, value in sorted(status.counts_by_status.items()))
    lines.append("")
    lines.append("Scientific status:")
    lines.extend(f"  {key}: {value}" for key, value in sorted(status.counts_by_scientific_status.items()))
    lines.append("")
    lines.append("Attention:")
    lines.extend(f"  {item.label}: {item.count}" for item in status.attention)
    if status.recent_notes:
        lines.append("")
        lines.append("Recent warning/todo notes:")
        for note in status.recent_notes:
            target = f" [{note.entity.uid}]" if note.entity else ""
            lines.append(f"  - {note.note_type}{target}: {_one_line(note.markdown_text)}")
    return "\n".join(lines) + "\n"


def _count_by(repo: LiteRepository, column: str, project_uid: str | None) -> dict[str, int]:
    if column not in {"type", "status", "scientific_status"}:
        raise ValueError(f"Unsupported count column: {column}")
    scope_sql, scope_params = _project_scope_sql(repo, project_uid)
    rows = repo.conn.execute(
        f"""
        SELECT e.{column} AS key, COUNT(*) AS n
        FROM entity e
        WHERE 1=1 {scope_sql}
        GROUP BY e.{column}
        ORDER BY e.{column}
        """,
        scope_params,
    ).fetchall()
    counts = {str(row["key"]): int(row["n"]) for row in rows}
    if column == "type" and repo.project_entity_type == "campaign":
        if "project" in counts:
            counts["project_group"] = counts.pop("project")
        if "campaign" in counts:
            counts["project"] = counts.pop("campaign")
    return counts


def _note_counts(repo: LiteRepository, project_uid: str | None) -> dict[str, int]:
    scope_sql, scope_params = _project_scope_sql(repo, project_uid)
    rows = repo.conn.execute(
        f"""
        SELECT n.note_type, COUNT(*) AS n
        FROM note n
        JOIN entity e ON e.id=n.entity_id
        WHERE 1=1 {scope_sql}
        GROUP BY n.note_type
        ORDER BY n.note_type
        """,
        scope_params,
    ).fetchall()
    return {str(row["note_type"]): int(row["n"]) for row in rows}


def _load_project(repo: LiteRepository, project_uid: str | None) -> EntityRef | None:
    if project_uid:
        row = repo.conn.execute(
            """
            SELECT uid, name, 'project' AS type, status, scientific_status
            FROM entity
            WHERE type=? AND uid=?
            """,
            (repo.project_entity_type, project_uid),
        ).fetchone()
    else:
        row = repo.conn.execute(
            """
        SELECT uid, name, 'project' AS type, status, scientific_status
        FROM entity
        WHERE type=?
        ORDER BY name, uid
        LIMIT 1
            """,
            (repo.project_entity_type,),
        ).fetchone()
    return _entity_ref(row) if row else None


def _pools_missing_datamak_marker(
    repo: LiteRepository, limit: int, project_uid: str | None
) -> tuple[int, list[EntityRef]]:
    where = """
        e.type='pool'
        AND NOT EXISTS (
            SELECT 1 FROM artifact a
            WHERE a.entity_id=e.id AND a.kind='datamak_pool_marker'
        )
    """
    return _count_and_sample(repo, where, limit, project_uid)


def _disconnected_entities(
    repo: LiteRepository, limit: int, project_uid: str | None
) -> tuple[int, list[EntityRef]]:
    where = f"""
        e.type != '{repo.project_entity_type}'
        AND NOT EXISTS (
            SELECT 1 FROM relation r
            WHERE r.source_entity_id=e.id OR r.target_entity_id=e.id
        )
    """
    return _count_and_sample(repo, where, limit, project_uid)


def _figures_with_warnings(
    repo: LiteRepository, limit: int, project_uid: str | None
) -> tuple[int, list[EntityRef]]:
    where = """
        e.type='figure'
        AND EXISTS (
            SELECT 1 FROM note n
            WHERE n.entity_id=e.id AND n.note_type='warning'
        )
    """
    return _count_and_sample(repo, where, limit, project_uid)


def _discovered_entities(
    repo: LiteRepository, limit: int, project_uid: str | None
) -> tuple[int, list[EntityRef]]:
    scope_sql, scope_params = _project_scope_sql(repo, project_uid)
    rows = repo.conn.execute(
        f"""
        SELECT e.uid, e.name, e.type, e.status, e.scientific_status
        FROM entity e
        WHERE e.metadata_json LIKE '%"discovery_source"%' {scope_sql}
        ORDER BY e.updated_at DESC, e.name
        LIMIT ?
        """,
        (*scope_params, limit),
    ).fetchall()
    count_row = repo.conn.execute(
        f"""
        SELECT COUNT(*) AS n
        FROM entity e
        WHERE e.metadata_json LIKE '%"discovery_source"%' {scope_sql}
        """,
        scope_params,
    ).fetchone()
    return int(count_row["n"]), [_entity_ref(row) for row in rows]


def _entities_with_note_type(
    repo: LiteRepository, note_type: str, limit: int, project_uid: str | None
) -> list[EntityRef]:
    scope_sql, scope_params = _project_scope_sql(repo, project_uid)
    rows = repo.conn.execute(
        f"""
        SELECT DISTINCT e.uid, e.name, e.type, e.status, e.scientific_status
        FROM note n
        JOIN entity e ON e.id=n.entity_id
        WHERE n.note_type=? {scope_sql}
        ORDER BY e.type, e.name
        LIMIT ?
        """,
        (note_type, *scope_params, limit),
    ).fetchall()
    return [_entity_ref(row) for row in rows]


def _count_and_sample(
    repo: LiteRepository, where_sql: str, limit: int, project_uid: str | None
) -> tuple[int, list[EntityRef]]:
    scope_sql, scope_params = _project_scope_sql(repo, project_uid)
    count_row = repo.conn.execute(
        f"SELECT COUNT(*) AS n FROM entity e WHERE {where_sql} {scope_sql}", scope_params
    ).fetchone()
    rows = repo.conn.execute(
        f"""
        SELECT e.uid, e.name, e.type, e.status, e.scientific_status
        FROM entity e
        WHERE {where_sql} {scope_sql}
        ORDER BY e.type, e.name
        LIMIT ?
        """,
        (*scope_params, limit),
    ).fetchall()
    return int(count_row["n"]), [_entity_ref(row) for row in rows]


def _recent_notes(repo: LiteRepository, limit: int, project_uid: str | None) -> list[RecentNote]:
    scope_sql, scope_params = _project_scope_sql(repo, project_uid)
    rows = repo.conn.execute(
        f"""
        SELECT
            n.note_type,
            n.markdown_text,
            n.created_at,
            e.uid,
            e.name,
            e.type,
            e.status,
            e.scientific_status
        FROM note n
        LEFT JOIN entity e ON e.id=n.entity_id
        WHERE n.note_type IN ('warning', 'todo') {scope_sql}
        ORDER BY n.created_at DESC, n.id DESC
        LIMIT ?
        """,
        (*scope_params, limit),
    ).fetchall()
    notes: list[RecentNote] = []
    for row in rows:
        entity = _entity_ref(row) if row["uid"] else None
        notes.append(
            RecentNote(
                note_type=str(row["note_type"]),
                markdown_text=str(row["markdown_text"]),
                created_at=str(row["created_at"]),
                entity=entity,
            )
        )
    return notes


def _project_scope_sql(
    repo: LiteRepository, project_uid: str | None, *, entity_alias: str = "e"
) -> tuple[str, tuple[str, ...]]:
    if project_uid is None:
        return "", ()
    return (
        f"""
        AND (
            {entity_alias}.uid = ?
            OR EXISTS (
                SELECT 1
                FROM relation project_membership
                JOIN entity project ON project.id=project_membership.target_entity_id
                WHERE project_membership.source_entity_id={entity_alias}.id
                  AND project_membership.relation_type='member_of'
                  AND project.type=?
                  AND project.uid=?
            )
        )
        """,
        (project_uid, repo.project_entity_type, project_uid),
    )


def _entity_ref(row: Any) -> EntityRef:
    return EntityRef(
        uid=str(row["uid"]),
        name=str(row["name"]),
        type=str(row["type"]),
        status=str(row["status"] or ""),
        scientific_status=str(row["scientific_status"] or ""),
    )


def _one_line(text: str, max_len: int = 120) -> str:
    compact = " ".join(text.split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1] + "..."
