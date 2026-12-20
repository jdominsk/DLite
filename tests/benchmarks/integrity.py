"""Measure catalog invariants on disposable data, including known failures."""
from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from dlite.adapters.pool_packet import build_pool_packet
from dlite.cli import build_parser
from dlite.core.db import init_db
from dlite.core.packet import import_packet
from dlite.core.repository import LiteRepository
from dlite.core.validate import has_errors, validate_packet


def _check(expected: dict, observed: dict) -> dict:
    return {"ok": expected == observed, "expected": expected, "observed": observed}


def _write_packet(path: Path, packet: dict) -> None:
    path.write_text(json.dumps(packet), encoding="utf-8")
    issues = validate_packet(path)
    if has_errors(issues):
        raise ValueError(f"Invalid benchmark packet: {issues}")


def _state(repo: LiteRepository, uid: str) -> dict:
    row = repo.get_entity(uid)
    fields = {key: row[key] for key in ("type", "name", "path", "status", "scientific_status")}
    return dict(fields, metadata=json.loads(row["metadata_json"]))


def _failed_import(root: Path) -> dict:
    db = init_db(root / "rollback.sqlite")
    path = root / "missing_target.json"
    _write_packet(path, {
        "schema_version": 2, "root_uid": "run",
        "entities": [{"uid": "new_run", "type": "simulation", "name": "New run"},
                     {"uid": "run", "type": "simulation", "name": "Run"}],
        "relations": [{"source_uid": "run", "relation_type": "uses_input",
                       "target_uid": "missing_input", "metadata": {"external_target": True}}],
    })
    original = dict(type="simulation", name="Run", status="failed", scientific_status="suspect", path="case",
                    metadata={"remote_status_sync": {"local_status": "failed"}})
    with LiteRepository(db) as repo:
        repo.upsert_entity(uid="run", **original)
        rejected = False
        try:
            import_packet(repo, path)
        except ValueError as error:
            if "missing_input" not in str(error):
                raise
            rejected = True
            repo.conn.rollback()
    # Only changes visible to another connection count as persisted.
    with LiteRepository(db) as repo:
        observed = _state(repo, "run")
        entities = len(repo.list_entities())
    return _check(dict(rejected=True, entities=1, **original),
                  dict(rejected=rejected, entities=entities, **observed))


def _pool_reference(path: Path) -> dict:
    db = init_db(path.parent / "history.sqlite")
    original = dict(type="history_file", name="History", path="history.nc", status="saved",
                    scientific_status="reference", metadata={"saved_step": 457})
    with LiteRepository(db) as repo:
        repo.upsert_entity(uid="history", **original)
        import_packet(repo, path)
    with LiteRepository(db) as repo:
        observed = _state(repo, "history")
        links = repo.outgoing_relations(repo.get_entity("pool")["id"])
        linked = any(r["relation_type"] == "uses_input" and r["target_uid"] == "history" for r in links)
    return _check(dict(linked=True, **original), dict(linked=linked, **observed))


def _missing_database(root: Path, command: str, *extra: str) -> dict:
    db = root / command / "absent.sqlite"
    args = build_parser().parse_args([command, str(db), *extra])
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        try:
            args.func(args)
            code = 0
        except SystemExit as error:
            code = error.code
    return _check(
        {"exit": 1 if command == "project-status" else 0, "database": False, "directory": False},
        {"exit": code, "database": db.exists(), "directory": db.parent.exists()},
    )


def probe_integrity(root: Path) -> dict[str, dict]:
    """Run in a fresh temporary directory. Keep failed checks in the baseline."""
    pool = root / "pool.json"
    _write_packet(pool, build_pool_packet(root, uid="pool", uses_dataset_uid="history"))
    return {
        "failed_import_atomic": _failed_import(root),
        "pool_preserves_history": _pool_reference(pool),
        "missing_status_read_only": _missing_database(root, "project-status"),
        "sync_dry_run_read_only": _missing_database(root, "sync-packet", str(pool), "--dry-run"),
    }
