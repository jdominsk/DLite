"""Compare catalog queries and candidate indexes on temporary databases only."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from dlite.core.agent_read import find_runs, project_summary
from dlite.core.db import init_db
from dlite.core.project_read import resolve_catalog
from dlite.core.recent_runs import _results, _visible_rows, recent_runs
from dlite.core.repository import LiteRepository, ReadOnlyRepository
from dlite.core.run_evidence import object_json
from dlite.core.user_config import register_project_profile

from . import workloads
from .catalog import NOW, seed_catalog
from .workloads import measure


INDEXES = {
    "existing": "",
    "membership": "CREATE INDEX bench_members ON relation(relation_type,target_entity_id,source_entity_id)",
    "events": "CREATE INDEX bench_events ON event(event_type,entity_id,id)",
}
STAMP = "2026-01-03T18:00:00Z"


def _seed(root: Path, size: int, index: str) -> Path:
    seed_catalog(root, size)
    database = root / "shared.sqlite"
    # One private project in the shared file and one legacy public file.
    for uid, db in (("hidden", database), ("other", root / "other.sqlite")):
        profile = root / (uid + ".json")
        profile.write_text(json.dumps({"schema_version": 1, "project_uid": uid, "project_name": uid,
                                       "database": db.name, "visibility": "private" if uid == "hidden" else "public"}))
        register_project_profile(profile, config_dir=root, workspace=root)
        with LiteRepository(db) as repo, repo.conn as conn:
            repo.upsert_entity(uid=uid, name=uid, type="project")
            repo.upsert_entity(uid=uid + "_run", name=uid, type="simulation", status="success")
            conn.execute("UPDATE entity SET updated_at='2026-01-01 00:00:00'")
            if uid == "other":
                conn.execute("UPDATE entity SET type='campaign' WHERE type='project'")
                conn.execute("PRAGMA user_version=0")
                continue
            repo.upsert_entity(uid="small_scan", name="Small scan", type="pool")
            repo.add_relation(source_uid="small_scan", relation_type="member_of", target_uid="alpha")
            repo.add_relation(source_uid="control", relation_type="member_of", target_uid="small_scan")
            repo.add_relation(source_uid="hidden_run", relation_type="member_of", target_uid="hidden")
            repo.add_relation(source_uid="hidden_run", relation_type="member_of", target_uid="scan")
            if index:
                conn.execute(index)
            # Six attempts exercise the five-attempt cutoff. Include checks with no row timestamp.
            for row in conn.execute("SELECT * FROM entity WHERE type='simulation'").fetchall():
                key = row["id"]
                metadata = object_json(row["metadata_json"])
                if key % 3 == 0 or row["uid"] == "control":
                    metadata["remote_status_sync"] = {"local_status": row["status"]}
                    conn.execute("UPDATE entity SET metadata_json=? WHERE id=?", (json.dumps(metadata), key))
                evidence = json.dumps({"run_path": row["path"], "source": "worker_check", "observed_at": STAMP,
                                       "job_id": metadata.get("job_id")})
                events = [("simulation_timing", evidence), ("unrelated", "{}")]
                events.extend(("remote_attempt", json.dumps({"attempt_id": i, "finished_at": f"2026-01-03T0{i}:00:00Z"}))
                              for i in range(1, 7))
                conn.executemany("""INSERT INTO event(entity_id,event_type,status,metadata_json,created_at)
                                    VALUES(?,?,'success',?,'2026-01-03 18:00:00')""",
                                 ((key, kind, raw) for kind, raw in events))
    return database


def _queries(repo, repeat):
    """Fetch the same page's evidence and pool links with and without SQL scoping."""
    conn = repo.conn
    report = {}

    def sample(label, sql, params):
        ms, rows = measure(lambda: list(conn.execute(sql, params)), repeat)
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
        report[label] = {"ms": ms, "rows": len(rows), "plan": plan}
        return rows

    beta, pool = (repo.get_entity(uid)["id"] for uid in ("beta", "small_scan"))
    sample("members", """SELECT source_entity_id FROM relation
                        WHERE target_entity_id=? AND relation_type='member_of'""", (beta,))
    sample("exists", """SELECT EXISTS(SELECT 1 FROM relation
                       WHERE target_entity_id=? AND relation_type='member_of')""", (beta,))
    page = [row[0] for row in conn.execute("SELECT id FROM entity WHERE uid LIKE 'case_%' ORDER BY uid LIMIT 10")]
    for label, sql, key, ids, order in (
        ("links", "SELECT target_entity_id,source_entity_id FROM relation WHERE relation_type='member_of'",
         "target_entity_id", [pool], ""),
        ("timing", "SELECT entity_id,metadata_json,created_at FROM event WHERE event_type='simulation_timing'",
         "entity_id", page, " ORDER BY id"),
        ("attempts", "SELECT entity_id,metadata_json,status FROM event WHERE event_type='remote_attempt'",
         "entity_id", page, " ORDER BY id DESC"),
    ):
        full = sample(label + "_full", sql + order, ())
        scoped = sql + f" AND {key} IN ({','.join('?' for _ in ids)})"
        selected = sample(label + "_scoped", scoped + order, ids)
        expected = [r for r in full if r[0] in ids]
        if order:
            # An entity-first index can serve per-run order without a global sort.
            desc = label == "attempts"
            by_entity = " ORDER BY entity_id DESC,id DESC" if desc else " ORDER BY entity_id,id"
            grouped = sample(label + "_grouped", scoped + by_entity, ids)
            if grouped != sorted(expected, key=lambda r: r[0], reverse=desc):
                raise AssertionError("Per-run event order changed")
        if sorted(map(tuple, selected)) != sorted(map(tuple, expected)):
            raise AssertionError(f"Different {label} rows")
    return report


def _components(repo, repeat):
    """Separate probes of visibility, metadata decoding and ordering, not additive timings."""
    projects = {"alpha", "beta"}

    def select():
        return _visible_rows(repo, projects, set())

    ms, (rows, _) = measure(select, repeat)
    statements = []
    repo.conn.set_trace_callback(statements.append)
    select()
    repo.conn.set_trace_callback(None)
    raw = [row["metadata_json"] for row in rows]
    decode, _ = measure(lambda: [object_json(value) for value in raw], repeat)
    results = _results(repo, projects, set(), NOW, {}, None)

    def rank():
        items = results.copy()
        items.sort(key=lambda r: (r["project_uid"], r["uid"]))
        items.sort(key=lambda r: r["activity_at"] or "", reverse=True)

    return {"visible_ms": ms, "visible_rows": len(rows), "visible_selects": sum(
        sql.lstrip().upper().startswith("SELECT") for sql in statements),
        "decode_entity_ms": decode, "sort_ms": measure(rank, repeat)[0]}


def _writes(root, index, repeat):
    def initialize(path):
        db = init_db(path)
        with LiteRepository(db) as repo:
            if index:
                repo.conn.execute(index)
        return db

    metrics, checks = {}, {}
    with patch.object(workloads, "init_db", initialize):
        workloads.measure_imports(root, repeat, metrics, checks)
    if not all(checks.values()) or metrics["import.replay_changes"]:
        raise AssertionError("Packet replay changed the fixture")
    # The ordinary packet does not insert events. Time committed batches separately.
    with LiteRepository(root / "import_0.sqlite") as repo:
        def append():
            with repo.conn:
                repo.conn.execute("""INSERT INTO event(entity_id,event_type)
                                     SELECT id,'simulation_timing' FROM entity WHERE type='simulation'""")
        metrics["append_100_events_ms"] = measure(append, repeat)[0]
    return metrics


def run(size=100, repeat=3):
    report = {"sqlite": sqlite3.sqlite_version, "size": size, "repeat": repeat, "variants": {}}
    baseline = {}
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp, DLITE_HOME=tmp, CODEX_HOME=tmp):
        for label, index in INDEXES.items():
            root = Path(tmp).resolve() / label
            root.mkdir()
            database = _seed(root, size, index)
            legacy = root / "other.sqlite"
            before = legacy.read_bytes()
            beta = resolve_catalog(project_uid="beta", config_dir=root)
            metrics = {}
            for name, read in (
                ("project_summary", lambda: project_summary(beta, now=NOW)),
                ("find_runs", lambda: find_runs(beta, pool_uid="scan", now=NOW)),
                ("recent_alpha", lambda: recent_runs(project_uid="alpha", config_dir=root, now=NOW)),
                ("recent_all", lambda: recent_runs(config_dir=root, now=NOW)),
                ("recent_grouped", lambda: recent_runs(group_by="pool", config_dir=root, now=NOW)),
            ):
                metrics[name], response = measure(read, repeat)
                if response != baseline.setdefault(name, response) or "hidden" in json.dumps(response):
                    raise AssertionError(f"{label} changed {name} or exposed private data")
            grouped = baseline["recent_grouped"]
            control, = baseline["recent_alpha"]["runs"]
            if (control["activity_at"] != "2026-01-03T06:00:00Z" or control["observed_at"] != STAMP
                    or baseline["project_summary"]["observations"]["undated"]):
                raise AssertionError("Missing latest attempt or worker checks")
            if (baseline["project_summary"]["simulations"] != size or baseline["find_runs"]["total"] != size
                    or baseline["recent_all"]["total"] != size + 2 or grouped["total"] != 3
                    or next(r["total"] for r in grouped["runs"] if r.get("pool_uid") == "scan") != size):
                raise AssertionError("Incorrect scope")
            with ReadOnlyRepository(legacy) as reader:
                if not reader.conn.execute("PRAGMA query_only").fetchone()[0] or before != legacy.read_bytes():
                    raise AssertionError("Legacy read changed the catalog")
            with ReadOnlyRepository(database) as repo:
                report["variants"][label] = {
                    "reads_ms": metrics, "sql": _queries(repo, repeat), "components": _components(repo, repeat),
                    "shared_bytes": database.stat().st_size, "writes": _writes(root, index, repeat),
                }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=100)
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    if args.size < 10 or args.repeat < 1:
        parser.error("Use at least ten cases and one timed sample.")
    print(json.dumps(run(args.size, args.repeat), indent=2))
