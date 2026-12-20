"""Timed operations and output measurements on temporary catalogs only."""
from __future__ import annotations

import json
import re
import statistics
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from dlite.core.db import init_db
from dlite.core.packet import import_packet
from dlite.core.project_status import build_project_status_from_path
from dlite.core.repository import LiteRepository
from dlite.menubar import snapshot

from .catalog import (ARCHIVED, FAILED, NOW, RESTART, agent_checks, prepare_agent_directory,
                      seed_catalog, snapshot_checks)


REPO = Path(__file__).resolve().parents[2]


def measure(action, repeat):
    """Discard one warm-up and retain the result of the last timed call."""
    action()
    samples = []
    for _ in range(repeat):
        result = None  # Release the previous snapshot outside the timed region.
        start = time.perf_counter_ns()
        result = action()
        samples.append((time.perf_counter_ns() - start) / 1e6)
    return round(statistics.median(samples), 3), result


def command(*args) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-B", "-m", "dlite.cli", *args],
                          cwd=REPO, capture_output=True, text=True, encoding="utf-8")


def cli(*args) -> str:
    result = command(*args)
    if result.returncode:
        raise RuntimeError(f"{args[0]} failed: {result.stderr}")
    return result.stdout


def scope_rejection(result: subprocess.CompletedProcess) -> bool:
    """A generic subprocess error or an empty success cannot satisfy a scope check."""
    if result.returncode == 0:
        return False
    if (result.returncode not in (1, 2) or "Traceback" in result.stderr
            or not re.search(r"project|profile|ambiguous|scope|unknown entity", result.stderr, re.I)):
        raise RuntimeError(f"Unexpected CLI failure: {result.stderr}")
    return not result.stdout.strip()


def measure_imports(root: Path, repeat: int, metrics: dict, checks: dict) -> None:
    """Use a new initialized database for every first import and its replay."""
    packet = root / "cases.json"
    uids = [f"run_{i}" for i in range(100)]
    packet.write_text(json.dumps({
        "schema_version": 2, "root_uid": "project",
        "entities": [{"uid": "project", "name": "Project", "type": "project"}] + [
            {"uid": uid, "type": "simulation", "name": uid, "status": "prepared"} for uid in uids],
        "relations": [{"source_uid": uid, "relation_type": "member_of", "target_uid": "project"}
                      for uid in uids],
    }), encoding="utf-8")
    times = {"insert": [], "replay": []}
    for i in range(repeat + 1):
        db = init_db(root / f"import_{i}.sqlite")
        with LiteRepository(db) as repo:
            for stage, samples in times.items():
                statements = Counter()
                before = repo.conn.total_changes
                if i == 0:  # Instrument only the untimed pass.
                    repo.conn.set_trace_callback(lambda sql: statements.update(sql.upper().split()[:1]))
                start = time.perf_counter_ns()
                import_packet(repo, packet)
                elapsed = (time.perf_counter_ns() - start) / 1e6
                if i == 0:
                    repo.conn.set_trace_callback(None)
                    metrics[f"import.{stage}_commits"] = statements["COMMIT"]
                    metrics[f"import.{stage}_changes"] = repo.conn.total_changes - before
                else:
                    samples.append(elapsed)
                # A second connection sees only persisted rows.
                with snapshot.ReadOnlyRepository(db) as reader:
                    members = reader.incoming_relations(reader.get_entity("project")["id"])
                    valid = sorted(r["source_uid"] for r in members if r["relation_type"] == "member_of") == sorted(uids)
                    checks[f"import.{stage}_members"] = checks.get(f"import.{stage}_members", True) and valid
    for stage, samples in times.items():
        metrics[f"import.{stage}_ms"] = round(statistics.median(samples), 3)


def measure_snapshot(root: Path, size: int, repeat: int, metrics: dict, checks: dict) -> None:
    selects = 0

    def trace(sql):
        nonlocal selects
        if sql.lstrip().upper().startswith("SELECT"):
            selects += 1

    class TracedRepository(snapshot.ReadOnlyRepository):
        def __init__(self, path):
            super().__init__(path)
            self.conn.set_trace_callback(trace)

    with patch.object(snapshot, "ReadOnlyRepository", TracedRepository):
        snapshot.local_snapshot(NOW, root)
    if not selects:
        raise RuntimeError("Snapshot SQL instrumentation did not observe any queries")
    metrics["snapshot_selects"] = selects
    metrics["snapshot_ms"], result = measure(lambda: snapshot.local_snapshot(NOW, root), repeat)
    checks.update(snapshot_checks(result, size))


def measure_agent(root: Path, size: int, repeat: int, metrics: dict, checks: dict, texts: dict) -> None:
    """Compare direct UID reads on identical catalogs, including shared and private registrations."""
    prepare_agent_directory(root)
    project = ("--project-uid", "beta")
    for key, action in (("uid_status", "project-status"), ("compact_status", "project-summary")):
        metrics[key + "_ms"], texts[key] = measure(lambda: cli(action, *project), repeat)
    texts["uid_directory"] = cli("list-projects")
    texts["compact_directory"] = cli("find-projects")
    texts["compact_runs"] = cli("find-runs", *project, "--pool-uid", "scan")
    texts["compact_stale"] = cli("find-runs", *project, "--state", "running")
    texts["compact_failed_runs"] = cli("find-runs", *project, "--state", "failed")
    for key, topic, uid in (("failure", "failure", FAILED), ("archive", "archive", ARCHIVED),
                            ("restart", "restart", RESTART), ("figure", "lineage", "chart")):
        if key in ("failure", "archive"):
            texts["uid_" + key] = cli("report", *project, "--entity", uid)
        texts["compact_" + key] = cli("entity-evidence", *project, "--entity", uid, "--topic", topic)
    # Reuse the existing list export after verifying the UID path returns the same rows.
    checks["agent_uid_equivalence"] = cli("list", *project) == texts["list"] and all(
        texts["uid_" + key] == texts[key] for key in ("directory", "failure", "archive")
    ) and texts["uid_status"] == texts["profile_status"]
    checks["agent_private_denied"] = scope_rejection(command("project-summary", "--project-uid", "hidden"))
    checks["agent_foreign_denied"] = scope_rejection(
        command("entity-evidence", *project, "--entity", "control", "--topic", "failure"))
    checks.update(agent_checks(texts, size))


def measure_catalog(root: Path, size: int, repeat: int):
    profile = seed_catalog(root, size)
    metrics, checks = {}, {}
    metrics["in_process_ms"], status = measure(lambda: build_project_status_from_path(profile), repeat)
    checks["profile_scope"] = bool(status.project and status.project.uid == "beta" and
                                   status.entity_total == size + 4 and status.counts_by_type.get("simulation") == size)
    metrics["cli_ms"], answer = measure(lambda: cli("project-status", profile), repeat)
    checks["cli_scope"] = (answer.splitlines()[:2] == ["Project status: Beta", f"Entities: {size + 4}"])
    measure_snapshot(root, size, repeat, metrics, checks)

    # A shared database alone cannot identify which of the two projects was requested.
    db = cli("resolve-project", "beta", "--field", "database")
    resolved = cli("resolve-project", "beta", "--field", "profile")
    if Path(db.strip()).resolve() != root / "shared.sqlite" or Path(resolved.strip()).resolve() != profile:
        raise RuntimeError("Project resolution did not return the temporary catalog and profile")
    bare = command("project-status", db.strip())
    checks["shared_db_label"] = scope_rejection(bare) or (
        bare.returncode == 0 and bare.stdout.startswith("Database status")
        and f"Entities: {size + 6}" in bare.stdout.splitlines())
    listing = cli("list", profile)
    expected = {"beta", "scan", "chart", "archive"} | {f"case_{i:05d}" for i in range(1, size + 1)}
    checks["list_scope"] = {line.split()[0] for line in listing.splitlines() if line.strip()} == expected
    other = command("report", profile, "--entity", "control")
    checks["report_scope"] = scope_rejection(other)

    texts = {
        "skill": (REPO / "skills/dlite/SKILL.md").read_text(encoding="utf-8"),
        "directory": cli("list-projects"), "resolve_db": db, "db_status": bare.stdout + bare.stderr,
        "resolve_profile": resolved,
        "profile_status": answer, "list": listing,
        "failure": cli("report", profile, "--entity", FAILED),
        "archive": cli("report", profile, "--entity", ARCHIVED),
        "restart": cli("report", profile, "--entity", RESTART),
        "figure": cli("report", profile, "--entity", "chart"),
    }
    checks["failure_log"] = f"{FAILED}/stderr.log" in texts["failure"]
    checks["archive_link"] = "archived_in" in texts["archive"] and "`archive`" in texts["archive"]
    checks["restart_record"] = f"{RESTART}/restart.nc" in texts["restart"]
    checks["figure_source"] = "plots" in texts["figure"] and ARCHIVED in texts["figure"]
    measure_agent(root, size, repeat, metrics, checks, texts)
    texts = {key: text.replace(str(root), "/fixture") for key, text in texts.items()}
    for key, text in texts.items():
        metrics[f"{key}_bytes"] = len(text.encode("utf-8"))
    metrics["discovery_bytes"] = sum(metrics[k + "_bytes"] for k in ("skill", "directory", "resolve_db", "db_status"))
    metrics["known_uid_bytes"] = sum(metrics[k + "_bytes"] for k in ("skill", "resolve_profile", "profile_status"))
    return metrics, checks, texts
