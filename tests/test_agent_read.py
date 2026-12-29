"""Read contracts on disposable catalogs. Leave real registrations untouched."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from dlite.cli import build_parser
from dlite.core.agent_read import find_projects, find_runs, project_summary
from dlite.core.project_read import resolve_catalog
from dlite.core.repository import LiteRepository
from dlite.core.user_config import load_user_index, save_user_index
from tests.benchmarks.agent_trial import cli_read, tool_read
from tests.benchmarks.catalog import NOW, STALE, seed_catalog


class AgentReadTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).resolve()
        env = patch.dict(os.environ, HOME=home.name, DLITE_HOME=home.name, CODEX_HOME=home.name)
        env.start()
        self.addCleanup(env.stop)
        self.profile = seed_catalog(self.root, 12)
        self.source = resolve_catalog(project_uid="beta")
        self.db = self.source.database
        self.parser = build_parser()

    def cli(self, *argv, error=False):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            args = self.parser.parse_args(list(map(str, argv)))
            if error:
                with self.assertRaises(SystemExit) as failure:
                    args.func(args)
                self.assertEqual(failure.exception.code, 1)
                self.assertEqual(output.getvalue(), "")
                return errors.getvalue()
            args.func(args)
        return json.loads(output.getvalue())

    def test_directory_has_no_paths_defaults_or_private_matches(self):
        index = load_user_index()
        index["projects"].extend({"uid": f"p{i}", "name": f"Scan {i}"} for i in range(7))
        save_user_index(index)
        directory = find_projects("sCAn")
        self.assertEqual(directory["total"], 7)
        self.assertTrue(directory["ambiguous"])
        self.assertEqual(len(directory["matches"]), 5)
        self.assertEqual(find_projects(" Beta ")["matches"], [{"uid": "beta", "name": "Beta"}])
        self.assertEqual(find_projects("unknown")["total"], 0)
        self.assertEqual(find_projects(allowed=frozenset())["matches"], [])

    def test_private_index_or_private_profile_precludes_database_open(self):
        for where in ("index", "profile"):
            index = load_user_index()
            index["projects"][1]["visibility"] = "private" if where == "index" else "public"
            save_user_index(index)
            profile = json.loads(self.profile.read_text())
            profile["visibility"] = "private" if where == "profile" else "public"
            self.profile.write_text(json.dumps(profile))
            with patch("dlite.core.project_read.ReadOnlyRepository", side_effect=AssertionError("opened")):
                self.assertEqual(self.cli("find-projects", "beta")["total"], 0)
                for cmd, extra in (("project-summary", ()), ("find-runs", ()),
                                   ("entity-evidence", ("--entity", STALE, "--topic", "files"))):
                    for selector in (("--project-uid", "beta"), (self.profile,)):
                        self.assertIn("Private", self.cli(cmd, *selector, *extra, error=True))

    def test_compact_reads_preserve_identity_and_catalog_bytes(self):
        before = self.db.read_bytes()
        for cmd, extra in (("project-summary", ()), ("find-runs", ("--state", "Failed")),
                           ("entity-evidence", ("--entity", STALE, "--topic", "files"))):
            self.assertEqual(self.cli(cmd, "--project-uid", "beta", *extra), self.cli(cmd, self.profile, *extra))
            self.assertIn("profile", self.cli(cmd, self.db, *extra, error=True))
        self.assertIn("registered", self.cli("project-summary", "--project-uid", "Beta", error=True))
        self.assertEqual(self.db.read_bytes(), before)

    def test_shared_pool_does_not_expand_membership(self):
        with LiteRepository(self.db) as repo:
            repo.add_relation(source_uid="control", relation_type="member_of", target_uid="scan")
        summary = project_summary(self.source, now=NOW)
        self.assertEqual(summary["outside"], {"linked": 1, "pool_cases": 1})
        self.assertEqual((summary["entities"], summary["simulations"], summary["attention"]), (16, 12, 2))
        first = find_runs(self.source, pool_uid="scan")
        last = find_runs(self.source, pool_uid="scan", cursor=first["next_cursor"])
        self.assertEqual(first["total"], 12)
        self.assertEqual([r["uid"] for r in first["runs"] + last["runs"]],
                         [f"case_{i:05d}" for i in range(1, 13)])
        self.assertIsNone(last["next_cursor"])
        self.assertEqual(find_runs(self.source, state=" FAILED ")["total"], 1)
        self.assertEqual(find_runs(self.source, state="failed' OR 1=1 --")["total"], 0)
        with self.assertRaises(ValueError):
            find_runs(resolve_catalog(project_uid="alpha"), pool_uid="scan")
        with self.assertRaises(ValueError):
            find_runs(self.source, pool_uid="chart")
        for bad in (True, -1, 2**63):
            with self.assertRaises(ValueError):
                find_runs(self.source, cursor=bad)

    def test_staleness_uses_observations_not_catalog_edits(self):
        self.assertFalse(find_runs(self.source, state="running", now=NOW - timedelta(days=2))["runs"][0]["stale"])
        self.assertTrue(find_runs(self.source, state="running", now=NOW)["runs"][0]["stale"])
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid=STALE, type="simulation_segment", name="Run", status="queued",
                               scientific_status="reviewed", metadata={
                                   "attempt_id": "a2", "machine": "polaris", "checked_at": "invalid",
                                   "remote_status_sync": {"local_status": "running", "observed_at": NOW.isoformat()},
                               })
        summary = project_summary(self.source, now=NOW)
        self.assertEqual(summary["activity"], {"active": 1, "stale": 1, "undated": 1})
        self.assertEqual(summary["observations"], {"oldest": None, "newest": None, "undated": 12})
        self.assertEqual(summary["scientific"], {"candidate": 11, "reviewed": 1})
        run, = find_runs(self.source, state="queued", now=NOW)["runs"]
        self.assertIsNone(run["observed_at"])
        self.assertEqual(run["attempt_id"], "a2")
        progress = self.cli("entity-evidence", self.profile, "--entity", STALE, "--topic", "restart")
        for key in ("observed_at", "attempt_id", "job_id", "active", "stale"):
            self.assertEqual(run[key], progress[key])

    def test_summary_preserves_escaped_dates_scheduler_evidence_and_project_scope(self):
        with LiteRepository(self.db) as repo:
            with repo.conn:
                repo.conn.executemany("UPDATE entity SET metadata_json=? WHERE uid=?", [
                    (r'{"checked_\u0061t":"2025-12-31T20:00:00Z"}', "case_00001"),
                    ('{"scheduler":{"checked_at":"2026-01-02T13:00:00Z"}}', "case_00002"),
                    ('{"remote_status_sync":{"local_status":"pending","job_state":"Q"}}', "case_00005"),
                    ('{"checked_at":"2026-01-03T23:00:00Z"}', "control"),
                ])
        summary = project_summary(self.source, now=NOW)
        self.assertEqual(summary["observations"], {
            "oldest": "2025-12-31T20:00:00Z", "newest": "2026-01-02T13:00:00Z", "undated": 9,
        })
        self.assertEqual(summary["activity"], {"active": 2, "undated": 1, "stale": 2})
        other = project_summary(resolve_catalog(project_uid="alpha"), now=NOW)
        self.assertEqual(other["types"], {"project": 1, "simulation": 1})
        self.assertEqual(other["observations"]["newest"], "2026-01-03T23:00:00Z")

    def test_legacy_scope_and_size_limits_are_explicit(self):
        profile = self.root / "legacy.json"
        profile.write_text(json.dumps({"schema_version": 1, "project_uid": "legacy", "database": "legacy.db"}))
        with LiteRepository(self.root / "legacy.db") as repo:
            repo.upsert_entity(uid="legacy", name="Legacy", type="project")
            for i in range(14):
                repo.upsert_entity(uid=str(i), name="Run", type="run", status=f"state_{i}")
            # Exercise the JSON limit without passing a synthetic path to the OS.
            with patch.object(Path, "exists", return_value=False):
                repo.add_artifact(entity_uid="0", kind="input", path="x" * 17000)
        summary = self.cli("project-summary", profile)
        self.assertEqual(summary["scope"], "legacy")
        self.assertEqual(summary["simulations"], sum(summary["operational"].values()) + summary["operational_omitted"])
        self.assertEqual(summary["operational_omitted"], 4)
        self.assertEqual(self.cli("find-runs", profile)["total"], 14)
        self.assertIn("16 KiB", self.cli("entity-evidence", profile, "--entity", "0", "--topic", "files", error=True))

    def test_trial_tools_match_cli_and_reject_outside_inputs(self):
        for name, params, argv in (
            ("find_projects", {}, []), ("project_summary", {"project_uid": "beta"}, ["--project-uid", "beta"]),
            ("find_runs", {"project_uid": "beta", "state": "running"}, ["--project-uid", "beta", "--state", "running"]),
            ("recent_runs", {"group_by": "pool", "limit": 1}, ["--group-by", "pool", "--limit", "1"]),
            ("entity_evidence", {"project_uid": "beta", "entity_uid": STALE, "topic": "files"},
             ["--project-uid", "beta", "--entity", STALE, "--topic", "files"]),
        ):
            self.assertEqual(tool_read(self.root, name, params), self.cli(name.replace("_", "-"), *argv))
        with patch("tests.benchmarks.agent_trial.resolve_catalog", side_effect=AssertionError("resolved")):
            for name, args in (("recent_runs", {"project_uid": "hidden"}),
                               ("project_summary", {"project_uid": "hidden"}), ("find_projects", {"config_dir": "/"}),
                               ("find_runs", {"project_uid": "beta", "db": "other"}), ("other", {})):
                with self.assertRaises(ValueError):
                    tool_read(self.root, name, args)

    def test_trial_cli_only_accepts_fixture_reads(self):
        self.assertEqual(json.loads(cli_read(["find-projects"])), find_projects())
        for argv in (["init", "other.sqlite"], ["project-summary", str(self.profile)],
                     ["list-projects", "--include-private"], ["find-projects", "--config-dir", "/"],
                     ["project-status", "--project-uid", "hidden"],
                     ["report", "--project-uid", "beta", "--output", "output.md"]):
            with self.assertRaises(ValueError):
                cli_read(argv)

    def test_serve_still_uses_the_configured_defaults(self):
        with patch("dlite.gui.app.serve") as serve:
            args = self.parser.parse_args(["serve", str(self.profile)])
            args.func(args)
            serve.assert_called_once_with(self.profile, host="127.0.0.1", port=8765)
