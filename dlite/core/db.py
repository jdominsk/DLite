from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from itertools import islice
from pathlib import Path


DEFAULT_SCHEMA = Path(__file__).resolve().parents[1] / "schema" / "dlite_schema.sql"
PROJECT_ENTITY_SCHEMA_VERSION = 1


def connect(db_path: str | Path, *, existing_only: bool = False) -> sqlite3.Connection:
    """Open a Datamak Lite SQLite database with useful defaults."""
    path = Path(db_path)
    conn = (sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)
            if existing_only else sqlite3.connect(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def project_entity_type(conn: sqlite3.Connection) -> str:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    return "project" if version >= PROJECT_ENTITY_SCHEMA_VERSION else "campaign"


def has_event_table(conn: sqlite3.Connection) -> bool:
    """Older catalogs can lack event history. Read-only views must not initialize it."""
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event'").fetchone() is not None


def id_batches(ids: Iterable[int]) -> Iterator[tuple[str, tuple[int, ...]]]:
    """Yield IN-list placeholders and bindings below SQLite's legacy 999-variable limit."""
    keys = iter(ids)
    while batch := tuple(islice(keys, 500)):
        yield ",".join("?" for _ in batch), batch


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Lock before reading current values, or isolate changes inside the caller's transaction."""
    if not conn.in_transaction:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            yield
        return

    conn.execute("SAVEPOINT dlite_write")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK TO dlite_write")
        raise
    finally:
        if conn.in_transaction:
            conn.execute("RELEASE dlite_write")


def migrate_project_entities(conn: sqlite3.Connection) -> None:
    """Rename registered projects while preserving broader project group entities."""
    if project_entity_type(conn) == "project":
        return
    with write_transaction(conn):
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
