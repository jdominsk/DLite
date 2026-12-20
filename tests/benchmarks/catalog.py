"""Synthetic project data and evidence checks for the DLite benchmarks."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from dlite.core.db import connect, init_db
from dlite.core.user_config import register_project_profile


NOW = datetime(2026, 1, 4, tzinfo=timezone.utc)
FAILED = "case_00002"
STALE = "case_00003"
ARCHIVED = "case_00001"
RESTART = "case_00004"


def seed_catalog(root: Path, count: int) -> Path:
    """Create Beta's cases and a single Alpha control in one SQLite file.

    Seed in bulk outside the timers. The separate import workload exercises
    production packet ingestion. No simulation directories are accessed.
    """
    if count < 5:
        raise ValueError("The catalog needs at least five cases.")
    database = init_db(root / "shared.sqlite")
    for uid in ("alpha", "beta"):
        workspace = root / uid
        workspace.mkdir()
        profile = workspace / "profile.json"
        profile.write_text(json.dumps({
            "schema_version": 1, "project_uid": uid, "project_name": uid.title(),
            "database": "../shared.sqlite", "local_only": True,
        }), encoding="utf-8")
        register_project_profile(profile, config_dir=root, workspace=workspace)

    # Keep the ground truth independent of DLite's filtering and status helpers.
    entities = [
        ("alpha", "project", "Alpha", None, "active", "{}"),
        ("control", "simulation", "Control", None, "failed", "{}"),
        ("beta", "project", "Beta", None, "active", "{}"),
        ("scan", "pool", "Scan", None, "prepared", "{}"),
        ("chart", "figure", "Summary", None, "available", "{}"),
        ("archive", "hpss_archive_collection", "Archive", "/archive/first", "verified",
         json.dumps({"source_path": "/pscratch/fixture/" + ARCHIVED, "exclude_restart_files": True})),
    ]
    links = [("control", "member_of", "alpha"), ("scan", "member_of", "beta"),
             ("chart", "member_of", "beta"), ("archive", "member_of", "beta"),
             ("chart", "plots", ARCHIVED), (ARCHIVED, "archived_in", "archive")]
    files = []
    states = {FAILED: "failed", STALE: "running", RESTART: "interrupted", "case_00005": "pending"}
    for i in range(1, count + 1):
        uid = f"case_{i:05d}"
        path = f"/pscratch/fixture/{uid}"
        metadata = {"machine": "perlmutter", "case_id": uid, "code": "GX"}
        if uid == STALE:
            metadata.update(checked_at="2026-01-01T00:00:00Z", job_id="123")
        if uid == RESTART:
            metadata.update(checkpoint_path=path + "/restart.nc", saved_step=500)
        entities.append((uid, "simulation", f"Case {i}", path, states.get(uid, "success"),
                         json.dumps(metadata, sort_keys=True)))
        links.extend([(uid, "member_of", "beta"), (uid, "member_of", "scan")])
        files.append((uid, "input", path + "/input.in"))
    files.extend([(FAILED, "stderr_log", f"/pscratch/fixture/{FAILED}/stderr.log"),
                  (RESTART, "restart_file", f"/pscratch/fixture/{RESTART}/restart.nc")])
    conn = connect(database)
    try:
        with conn:
            conn.executemany(
                """INSERT INTO entity(uid,type,name,path,status,metadata_json,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,'2026-01-01 00:00:00','2026-01-01 00:00:00')""", entities)
            conn.executemany(
                """INSERT INTO relation(source_entity_id,relation_type,target_entity_id)
                   VALUES ((SELECT id FROM entity WHERE uid=?),?,(SELECT id FROM entity WHERE uid=?))""",
                links)
            conn.executemany(
                """INSERT INTO artifact(entity_id,kind,path)
                   VALUES ((SELECT id FROM entity WHERE uid=?),?,?)""", files)
    finally:
        conn.close()
    return root / "beta" / "profile.json"


def snapshot_checks(snapshot: dict, count: int) -> dict:
    """Check identities as well as counts, including one out-of-scope run."""
    projects = {p["uid"]: p for p in snapshot["projects"]}
    if set(projects) != {"alpha", "beta"} or any(p["state"] == "unavailable" for p in projects.values()):
        raise RuntimeError("Snapshot could not load both fixture projects")
    beta = projects["beta"]
    runs = {run["uid"]: run for run in beta["simulations"]}
    expected = {f"case_{i:05d}" for i in range(1, count + 1)}
    members = {uid for pool in beta["pool_groups"] if pool["uid"] == "scan" for uid in pool["member_uids"]}
    return {
        "project_cases": (len(beta["simulations"]) == count and set(runs) == expected
                          and [r["uid"] for r in projects["alpha"]["simulations"]] == ["control"]),
        "pool_membership": members == expected,
        "case_counts": (beta["successful"], beta["running"], beta["pending"], beta["attention"])
                       == (count - 4, 1, 1, 2),
        "stale_activity": {uid for uid, r in runs.items() if r["stale_activity"]} == {STALE},
        "archive_review": runs.get(ARCHIVED, {}).get("details", {}).get("archive_state") == "review",
    }
