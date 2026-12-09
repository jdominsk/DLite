from __future__ import annotations

import sqlite3
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SCHEMA = REPO_ROOT / "schema" / "datamak_lite_schema.sql"
PROJECT_ENTITY_SCHEMA_VERSION = 1


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open a Datamak Lite SQLite database with useful defaults."""
    conn = sqlite3.connect(Path(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def project_entity_type(conn: sqlite3.Connection) -> str:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    return "project" if version >= PROJECT_ENTITY_SCHEMA_VERSION else "campaign"


def migrate_project_entities(conn: sqlite3.Connection) -> None:
    """Rename registered projects while preserving broader project group entities."""
    if project_entity_type(conn) == "project":
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if project_entity_type(conn) == "campaign":
            conn.execute("UPDATE entity SET type='project_group' WHERE type='project'")
            conn.execute("UPDATE entity SET type='project' WHERE type='campaign'")
            conn.execute(f"PRAGMA user_version = {PROJECT_ENTITY_SCHEMA_VERSION}")


def init_db(db_path: str | Path, schema_path: str | Path = DEFAULT_SCHEMA) -> Path:
    """Create or migrate a Datamak Lite database in place."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    schema = Path(schema_path).read_text()
    conn = connect(db_path)
    try:
        conn.executescript(schema)
        migrate_project_entities(conn)
    finally:
        conn.close()
    return db_path
