from __future__ import annotations

import json
import sqlite3
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from .db import connect, init_db, migrate_project_entities, project_entity_type, write_transaction
from .project_metadata import normalize_project_fields


def _json(data: dict[str, Any] | None) -> str:
    return json.dumps(data or {}, sort_keys=True)


class LiteRepository:
    """Small repository wrapper around the code-agnostic Datamak Lite schema."""

    def __init__(self, db_path: str | Path, *, existing_only: bool = False):
        self.db_path = Path(db_path)
        if not existing_only and not self.db_path.exists():
            init_db(self.db_path)
        self.conn = connect(self.db_path, existing_only=existing_only)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "LiteRepository":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _upsert(self, table: str, key: dict[str, Any], values: dict[str, Any], *, preserve_existing: bool = False) -> int:
        """Keep the row ID and skip writes, including AUTOINCREMENT, on replay.

        Table and column names come only from the fixed helpers below. Bind
        every value, including nullable note keys. Join an open transaction
        so an importer can commit or roll back the whole packet.
        """
        with nullcontext() if self.conn.in_transaction else write_transaction(self.conn):
            where = " AND ".join(f"{column} IS ?" for column in key)
            row = self.conn.execute(
                f"SELECT * FROM {table} WHERE {where}", tuple(key.values())
            ).fetchone()
            if row is None:
                fields = {**key, **values}
                columns = ", ".join(fields)
                placeholders = ", ".join("?" for _ in fields)
                cursor = self.conn.execute(
                    f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(fields.values())
                )
                return int(cursor.lastrowid)
            if not preserve_existing and any(row[column] != value for column, value in values.items()):
                assignments = ", ".join(f"{column}=?" for column in values)
                if table == "entity":
                    assignments += ", updated_at=datetime('now')"
                self.conn.execute(
                    f"UPDATE {table} SET {assignments} WHERE id=?", (*values.values(), row["id"])
                )
            return int(row["id"])

    def upsert_entity(
        self,
        *,
        uid: str,
        type: str,
        name: str,
        path: str | None = None,
        status: str = "unknown",
        scientific_status: str = "candidate",
        description: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> int:
        if type == "campaign":
            type = "project"
        if type in {"project", "project_group"}:
            migrate_project_entities(self.conn)
        return self._upsert("entity", {"uid": uid}, {
            "type": type, "name": name, "path": path, "status": status,
            "scientific_status": scientific_status, "description": description,
            "metadata_json": _json(normalize_project_fields(metadata or {})),
        })

    def get_entity(self, uid_or_id: str | int) -> sqlite3.Row:
        if isinstance(uid_or_id, int):
            row = self.conn.execute("SELECT * FROM entity WHERE id=?", (uid_or_id,)).fetchone()
        else:
            row = self.conn.execute("SELECT * FROM entity WHERE uid=?", (uid_or_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown entity: {uid_or_id}")
        return row

    @property
    def project_entity_type(self) -> str:
        return project_entity_type(self.conn)

    def list_entities(self, *, project_uid: str | None = None) -> list[sqlite3.Row]:
        """List entities, optionally restricted to one project profile.

        Project membership is intentionally direct rather than recursive.
        ``member_of`` is also used for pool/case and analysis/figure
        containment, and mixed-shot pools may contain cases from more than
        one project.  Direct membership lets a shared pool belong to both
        projects while each case remains visible only in its true shot.
        """

        if project_uid is not None and not self.uses_project_scoping(project_uid):
            project_uid = None
        scope, params = self.project_scope_sql(project_uid)
        return list(self.conn.execute(f"SELECT e.* FROM entity e WHERE 1=1 {scope} ORDER BY e.type, e.name", params))

    def project_scope_sql(self, project_uid: str | None) -> tuple[str, tuple[str, ...]]:
        """Filter entity alias e by direct membership. None selects the entire database."""
        if project_uid is None:
            return "", ()
        return (
            """
            AND (e.uid = ? OR EXISTS (
                SELECT 1 FROM relation r
                JOIN entity project ON project.id = r.target_entity_id
                WHERE r.source_entity_id = e.id AND r.relation_type = 'member_of'
                  AND project.type = ? AND project.uid = ?
            ))
            """,
            (project_uid, self.project_entity_type, project_uid),
        )

    def entity_in_project(self, entity_id: int, project_uid: str) -> bool:
        """Check the project itself or a direct member after deciding whether to scope."""
        scope, params = self.project_scope_sql(project_uid)
        return self.conn.execute(
            f"SELECT 1 FROM entity e WHERE e.id=? {scope}", (entity_id, *params)
        ).fetchone() is not None

    def project_entity_ids(self, project_uid: str) -> set[int]:
        return {int(row["id"]) for row in self.list_entities(project_uid=project_uid)}

    def uses_project_scoping(self, project_uid: str) -> bool:
        """Return whether a profile should be filtered inside its database.

        Legacy Datamak Lite databases commonly contain one project and no
        explicit project membership links.  Preserve their historical
        all-objects view.  A multi-project database, or any database with
        explicit direct membership for this project, uses filtered views.
        """

        row = self.conn.execute(
            """
            SELECT EXISTS(SELECT 1 FROM entity other WHERE other.type=p.type AND other.id<>p.id)
                OR EXISTS(SELECT 1 FROM relation r WHERE r.target_entity_id=p.id AND r.relation_type='member_of')
            FROM entity p WHERE p.uid=? AND p.type=?
            """,
            (project_uid, self.project_entity_type),
        ).fetchone()
        if row is None:
            raise ValueError(f"Project {project_uid!r} is missing from the database.")
        return bool(row[0])

    def add_relation(
        self,
        *,
        source_uid: str,
        relation_type: str,
        target_uid: str,
        note: str = "",
        metadata: dict[str, Any] | None = None,
        preserve_existing: bool = False,
    ) -> int:
        return self._upsert("relation", {
            "source_entity_id": self.get_entity(source_uid)["id"],
            "relation_type": relation_type, "target_entity_id": self.get_entity(target_uid)["id"],
        }, {"note": note, "metadata_json": _json(metadata)}, preserve_existing=preserve_existing)

    def outgoing_relations(self, entity_id: int) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                """
                SELECT r.*, e.uid AS target_uid, e.name AS target_name, e.type AS target_type
                FROM relation r
                JOIN entity e ON e.id = r.target_entity_id
                WHERE r.source_entity_id=?
                ORDER BY r.relation_type, e.name
                """,
                (entity_id,),
            )
        )

    def incoming_relations(self, entity_id: int) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                """
                SELECT r.*, e.uid AS source_uid, e.name AS source_name, e.type AS source_type
                FROM relation r
                JOIN entity e ON e.id = r.source_entity_id
                WHERE r.target_entity_id=?
                ORDER BY r.relation_type, e.name
                """,
                (entity_id,),
            )
        )

    def add_artifact(
        self,
        *,
        entity_uid: str,
        kind: str,
        path: str,
        format: str | None = None,
        description: str = "",
        metadata: dict[str, Any] | None = None,
        preserve_existing: bool = False,
    ) -> int:
        file_path = Path(path).expanduser()
        stat = file_path.stat() if file_path.exists() else None
        mtime = self.conn.execute("SELECT datetime(?, 'unixepoch')", (stat.st_mtime,)).fetchone()[0] if stat else None
        return self._upsert("artifact", {
            "entity_id": self.get_entity(entity_uid)["id"], "kind": kind, "path": path,
        }, {
            "format": format, "description": description, "exists_on_disk": int(stat is not None),
            "size_bytes": stat.st_size if stat else None, "mtime": mtime, "metadata_json": _json(metadata),
        }, preserve_existing=preserve_existing)

    def artifacts_for_entity(self, entity_id: int) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM artifact WHERE entity_id=? ORDER BY kind, path", (entity_id,)))

    def add_metric(
        self,
        *,
        entity_uid: str,
        name: str,
        value: float | None,
        unit: str | None = None,
        context: dict[str, Any] | None = None,
        source_artifact_id: int | None = None,
        preserve_existing: bool = False,
    ) -> int:
        return self._upsert("metric", {
            "entity_id": self.get_entity(entity_uid)["id"], "name": name, "context_json": _json(context),
        }, {"value": value, "unit": unit, "source_artifact_id": source_artifact_id},
            preserve_existing=preserve_existing)

    def metrics_for_entity(self, entity_id: int) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM metric WHERE entity_id=? ORDER BY name", (entity_id,)))

    def add_note(
        self,
        *,
        markdown_text: str,
        entity_uid: str | None = None,
        relation_id: int | None = None,
        author: str = "",
        note_type: str = "comment",
    ) -> int:
        return self._upsert("note", {
            "entity_id": self.get_entity(entity_uid)["id"] if entity_uid else None,
            "relation_id": relation_id, "author": author, "note_type": note_type, "markdown_text": markdown_text,
        }, {})

    def notes_for_entity(self, entity_id: int) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM note WHERE entity_id=? ORDER BY created_at, id", (entity_id,)))


class ReadOnlyRepository(LiteRepository):
    """Open one consistent snapshot without creating or migrating a catalog."""

    def __init__(self, path: str | Path):
        self.db_path = Path(path).expanduser().resolve()
        if not self.db_path.is_file():
            raise FileNotFoundError(f"Project database does not exist: {self.db_path}")
        self.conn = sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True, timeout=2)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA query_only = ON")
        self.conn.execute("BEGIN")
