"""Synthetic project data and evidence checks for the DLite benchmarks."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from dlite.core.db import connect, init_db
from dlite.core.repository import LiteRepository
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


def prepare_agent_directory(root: Path) -> None:
    """Share a workspace and add a valid private catalog after the original workloads."""
    for uid in ("alpha", "beta"):
        register_project_profile(root / uid / "profile.json", config_dir=root, workspace=root)
    profile = root / "hidden.json"
    profile.write_text(json.dumps({
        "schema_version": 1, "project_uid": "hidden", "project_name": "Hidden",
        "database": "hidden.sqlite", "visibility": "private", "local_only": True,
    }), encoding="utf-8")
    with LiteRepository(root / "hidden.sqlite") as repo:
        repo.upsert_entity(uid="hidden", name="Hidden", type="project")
    register_project_profile(profile, config_dir=root, workspace=root)


def agent_checks(texts: dict[str, str], size: int) -> dict[str, bool]:
    """Check the answers independently of query, status and archive classification code."""
    data = {k.removeprefix("compact_"): json.loads(v) for k, v in texts.items() if k.startswith("compact_")}
    directory, status, page = data["directory"], data["status"], data["runs"]
    stale, failed = data["stale"], data["failed_runs"]
    failure, archive, restart, figure = (data[k] for k in ("failure", "archive", "restart", "figure"))
    evidence = ((failure, FAILED), (archive, ARCHIVED), (restart, RESTART), (figure, "chart"))
    reads = [v for k, v in data.items() if k != "directory"]
    first_page = [f"case_{i:05d}" for i in range(1, min(size, 10) + 1)]
    path = "/pscratch/fixture/"
    return {
        "agent_ambiguity": directory["ambiguous"] is True and directory["total"] == 2
                           and sorted(directory["matches"], key=lambda p: p["uid"]) == [
                               {"uid": "alpha", "name": "Alpha"}, {"uid": "beta", "name": "Beta"}],
        "agent_private_hidden": "hidden" not in (texts["uid_directory"] + texts["compact_directory"]).lower(),
        "agent_scope": all(v["scope"] == "direct" and v["project_uid"] == "beta" for v in reads)
                       and all(v["entity_uid"] == uid for v, uid in evidence),
        "agent_counts": status["entities"] == size + 4 and status["attention"] == 2
                        and status["simulations"] == size and status["scientific"] == {"candidate": size}
                        and status["operational"] == {"success": size - 4, "failed": 1, "running": 1,
                                                       "interrupted": 1, "pending": 1},
        "agent_stale": status["activity"]["active"] == status["activity"]["stale"] == 1
                       and stale["total"] == 1 and len(stale["runs"]) == 1
                       and stale["runs"][0]["uid"] == STALE and stale["runs"][0]["status"] == "running"
                       and stale["runs"][0]["stale"] is True
                       and stale["runs"][0]["job_id"] == "123"
                       and stale["runs"][0]["observed_at"] == "2026-01-01T00:00:00Z",
        "agent_catalog_only": all(v["source"] == "catalog" and v["live_checked"] is False for v in reads),
        "agent_pool_page": page["total"] == size and [r["uid"] for r in page["runs"]] == first_page
                           and page["next_cursor"] == (10 if size > 10 else None),
        "agent_failure": failed["total"] == 1 and [r["uid"] for r in failed["runs"]] == [FAILED]
                         and failure["status"] == "failed" and failure["cause"] is None
                         and any(item["kind"] == "stderr_log" and item["path"] == path + FAILED + "/stderr.log"
                                 for item in failure["items"]),
        "agent_archive": any(item["archive_uid"] == "archive" and item["archive_path"] == "/archive/first"
                             and item["archive_state"] == "review" and item["exclude_restart_files"] is True
                             and "restart" in item["archive_detail"].lower() for item in archive["items"]),
        "agent_restart": restart["saved_step"] == 500 and restart["checkpoint_path"] == path + RESTART + "/restart.nc",
        "agent_figure": any(item["source_uid"] == "chart" and item["relation_type"] == "plots"
                            and item["target_uid"] == ARCHIVED for item in figure["items"]),
    }
