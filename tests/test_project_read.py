"""End-to-end project selection on disposable shared and legacy catalogs."""
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dlite.cli import build_parser
from dlite.core.project_read import resolve_catalog
from dlite.core.repository import LiteRepository
from dlite.core.user_config import load_user_index, save_user_index
from dlite.menubar.snapshot import local_snapshot
from tests.benchmarks.catalog import NOW, seed_catalog


class ProjectReadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        home = patch.dict(os.environ, DLITE_HOME=str(self.root), HOME=str(self.root), CODEX_HOME=str(self.root))
        home.start()
        self.addCleanup(home.stop)
        self.profile = seed_catalog(self.root, 5)
        self.db = self.root / "shared.sqlite"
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
                self.assertIn("ERROR:", errors.getvalue())
                return errors.getvalue()
            args.func(args)
        return output.getvalue()

    def snapshot(self):
        return {p["uid"]: p for p in local_snapshot(NOW, self.root)["projects"]}

    def test_registered_uid_matches_profile_and_dashboard(self):
        before = self.db.read_bytes()
        for command, extra in (("project-status", ["--json"]), ("list", []),
                               ("report", ["--entity", "chart"]), ("project-coverage", ["--json"])):
            self.assertEqual(self.cli(command, "--project-uid", "beta", *extra),
                             self.cli(command, self.profile, *extra))
        result = json.loads(self.cli("project-status", "--project-uid", "beta", "--json"))
        self.assertEqual((result["project"]["uid"], result["scope"], result["entity_total"]), ("beta", "direct", 9))
        self.assertEqual(result["counts_by_type"]["simulation"], 5)
        self.assertEqual(json.loads(self.cli("project-coverage", self.profile, "--json"))["direct_members"], 8)
        listing = {row.split()[0] for row in self.cli("list", self.profile).splitlines()}
        beta = self.snapshot()["beta"]
        self.assertEqual(listing, {"beta"} | {r["uid"] for r in beta["simulations"] + beta["catalog"]})
        self.assertNotIn("control", listing)
        self.assertIn("Project UID: beta", self.cli("project-status", self.profile))
        self.assertIn("Unknown entity in project", self.cli("report", self.profile, "--entity", "control", error=True))
        self.assertEqual(self.db.read_bytes(), before)

    def test_database_wide_is_explicit(self):
        status = json.loads(self.cli("project-status", self.db, "--json"))
        self.assertEqual((status["project"], status["scope"], status["entity_total"]), (None, "database", 11))
        self.assertTrue(self.cli("project-status", self.db).startswith("Database status"))
        self.assertIn("control", self.cli("list", self.db))
        self.assertIn("entire database", self.cli("report", self.db, "--entity", "control"))
        self.cli("project-coverage", self.db, error=True)

    def test_missing_wrong_or_ambiguous_identity_never_returns_all_rows(self):
        for selector in ("Beta", "profile", "", "unknown"):
            self.cli("project-status", "--project-uid", selector, error=True)
        original = json.loads(self.profile.read_text())
        for change in ({"project_uid": "alpha"}, {"database": "../other.sqlite"}, {"project_uid": None}):
            self.profile.write_text(json.dumps({**original, **change}))
            self.cli("list", "--project-uid", "beta", error=True)
            self.cli("project-status", self.profile, error=True)
            projects = self.snapshot()
            self.assertEqual(projects["beta"]["state"], "unavailable")
            self.assertNotEqual(projects["alpha"]["state"], "unavailable")
        self.assertFalse((self.root / "other.sqlite").exists())
        self.profile.write_text(json.dumps(original))
        index = load_user_index()
        index["projects"].append(index["projects"][1].copy())
        save_user_index(index)
        self.cli("project-status", "--project-uid", "beta", error=True)
        self.assertEqual(self.snapshot()["beta"]["state"], "unavailable")

    def test_single_project_fallback_requires_the_requested_project_row(self):
        path = self.root / "legacy #?.sqlite"
        with LiteRepository(path) as repo:
            repo.upsert_entity(uid="single", name="Single", type="project")
            repo.upsert_entity(uid="old", name="Old", type="simulation")
        profile = self.root / "standalone.json"
        for uid in ("missing", "old", " ", None):
            profile.write_text(json.dumps({"database": path.name, "project_uid": uid}))
            for args in (("list",), ("project-status",), ("report",), ("project-coverage",)):
                self.cli(*args, profile, error=True)
        profile.write_text(json.dumps({"database": path.name, "campaign_uid": "single"}))
        self.assertIn("old", self.cli("list", profile))
        self.assertEqual(json.loads(self.cli("campaign-status", profile, "--json"))["scope"], "legacy")
        with resolve_catalog(profile).open() as repo:
            with self.assertRaises(sqlite3.OperationalError):
                repo.conn.execute("CREATE TABLE unexpected(x)")

    def test_missing_reads_and_dry_run_leave_no_files(self):
        missing = self.root / "absent" / "catalog.sqlite"
        for command in ("list", "report", "project-status"):
            self.cli(command, missing, error=True)
        with patch("dlite.core.sync.subprocess.run") as scp:
            planned = self.cli("sync-packet", missing, "host:/packet.json", "--dry-run")
            self.assertIn(str(missing.parent / "packets"), planned)
            scp.assert_not_called()
        self.assertFalse(missing.parent.exists())

    def test_profile_symlink_and_report_output_cannot_bypass_selection(self):
        alias = self.root / "alias.json"
        alias.symlink_to(self.db)
        self.cli("list", alias, error=True)
        for path in (alias, self.profile):
            before = path.read_bytes()
            self.cli("report", "--project-uid", "beta", "--entity", "chart", "--output", path, error=True)
            self.assertEqual(path.read_bytes(), before)

    def test_linked_profile_uses_physical_sources_and_preserves_registered_workspace(self):
        workspace = self.root / "A space"
        folder = workspace / "config"
        folder.mkdir(parents=True)
        profile = folder / "local.json"
        profile.write_text(json.dumps({
            "schema_version": 1, "project_uid": "local", "database": "local.sqlite",
            "folder_inventories": ["inventory.txt"],
        }))
        (folder / "inventory.txt").write_text(str(workspace / "entry") + "\n")
        self.cli("register-project", profile, "--workspace", workspace)
        link = self.root / "alpha" / "link.json"
        link.symlink_to(profile)
        database = resolve_catalog(link).database
        self.assertEqual(database, folder / "local.sqlite")
        before = self.db.read_bytes()
        self.assertIn(str(database), self.cli("refresh-project", link, "--dry-run"))
        self.assertFalse(database.exists())
        self.assertIn(str(database), self.cli("refresh-project", link))
        self.assertTrue(database.is_file())
        self.assertFalse((link.parent / "local.sqlite").exists())
        self.assertEqual(self.cli("list", link), self.cli("list", "--project-uid", "local"))
        self.assertEqual(self.cli("resolve-project", "local", "--field", "workspace").strip(), str(workspace))
        self.assertEqual(self.db.read_bytes(), before)

    def test_profile_drift_stops_refresh_and_preparation_before_writes(self):
        original = json.loads(self.profile.read_text())
        registered = load_user_index()
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="scan", type="pool", name="Scan", path="/grand/scan",
                               metadata={"machine": "polaris"})
        before = self.db.read_bytes()
        prepare = ("prepare-job", "--project-uid", "beta", "--pool-uid", "scan")
        preview = json.loads(self.cli(*prepare, "--dry-run"))
        self.assertEqual((preview["project_uid"], preview["database"]), ("beta", str(self.db)))
        with (patch.dict(os.environ, DLITE_HOME=str(self.root / "empty")),
              patch("dlite.core.job_preparation.prepare_job", side_effect=AssertionError("prepared stale project")),
              patch("dlite.core.project_profile.init_db", side_effect=AssertionError("opened wrong database"))):
            for drift in ({"database": "moved.sqlite"}, {"project_uid": "moved"}):
                self.profile.write_text(json.dumps({**original, **drift}))
                for options in ([], ["--dry-run"]):
                    extra = ["--config-dir", self.root, *options]
                    self.cli("refresh-project", self.profile, *extra, error=True)
                    self.cli(*prepare, *extra, error=True)
        self.assertEqual(load_user_index(), registered)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertFalse((self.profile.parent / "moved.sqlite").exists())

    def test_same_name_candidates_include_only_folder_labels(self):
        index = load_user_index()
        for project, folder in zip(index["projects"], ("First scan", "Replay")):
            project.update(name="Twin", workspace=str(self.root / folder))
        save_user_index(index)
        result = json.loads(self.cli("find-projects", "Twin"))
        self.assertTrue(result["ambiguous"])
        self.assertEqual([m["folder"] for m in result["matches"]], ["First scan", "Replay"])
        self.assertNotIn(str(self.root), str(result))
        message = self.cli("resolve-project", "Twin", error=True)
        self.assertIn("alpha (First scan)", message)
        self.assertIn("beta (Replay)", message)

    def test_scoped_report_checks_physical_destination_and_explicit_export(self):
        local, other = self.profile.parent, self.root / "alpha"
        link = local / "shortcut"
        link.symlink_to(other, target_is_directory=True)
        args = ("report", "--project-uid", "beta", "--entity", "chart")
        contents = self.cli(*args)
        before = self.db.read_bytes()
        self.cli(*args, "--output", local / "summary.md")
        self.assertEqual((local / "summary.md").read_text(), contents)
        for parent in (other, link, self.root / "outside"):
            dest = parent / "reports" / "chart.md"
            self.assertIn("--allow-external-output", self.cli(*args, "--output", dest, error=True))
            self.assertFalse(dest.parent.exists())
        for protected in (other / "profile.json", self.profile, self.db, self.root / "projects.json"):
            self.cli(*args, "--output", protected, "--allow-external-output", error=True)
        (other / "existing.md").write_text("original")
        (local / "alias.md").hardlink_to(other / "existing.md")
        self.cli(*args, "--output", local / "alias.md", error=True)
        self.assertEqual((other / "existing.md").read_text(), "original")
        exported = self.cli(*args, "--output", link / "export.md", "--allow-external-output")
        self.assertIn(str(other / "export.md"), exported)
        self.assertEqual((other / "export.md").read_text(), contents)
        self.cli("report", self.db, "--entity", "control", "--output", self.root / "all.md")
        self.assertIn("entire database", (self.root / "all.md").read_text())
        self.assertEqual(self.db.read_bytes(), before)

    def test_report_stops_on_nested_workspace_or_changed_registration(self):
        index = load_user_index()
        nested = self.profile.parent / "foreign"
        index["projects"][0]["workspace"] = str(nested)
        save_user_index(index)
        args = ("report", self.profile, "--entity", "chart", "--output")
        self.cli(*args, nested / "result.md", error=True)
        self.assertFalse(nested.exists())

        def switch(*args, **kwargs):
            index["projects"][1]["workspace"] = str(self.root)
            save_user_index(index)
            return "old report"

        path = self.profile.parent / "result.md"
        with patch("dlite.cli.render_entity_report", side_effect=switch):
            self.assertIn("changed", self.cli(*args, path, error=True))
        self.assertFalse(path.exists())

    def test_private_discovery_requires_explicit_selection(self):
        index = load_user_index()
        index["projects"][0]["visibility"] = "private"
        save_user_index(index)
        for extra in ([], ["--json"]):
            self.assertNotIn("alpha", self.cli("list-projects", *extra).lower())
            self.assertIn("alpha", self.cli("list-projects", "--include-private", *extra))
        self.cli("resolve-project", error=True)
        self.assertIn("alpha", self.cli("resolve-project", "alpha"))
        self.assertIn("Alpha", self.cli("project-status", "--project-uid", "alpha"))
        self.profile.write_text(json.dumps({**json.loads(self.profile.read_text()), "visibility": "private"}))
        self.assertEqual(json.loads(self.cli("list-projects", "--json")), [])
        self.cli("resolve-project", "Beta", error=True)

    def test_shared_run_uses_only_its_projects_results_and_archives(self):
        with LiteRepository(self.db) as repo:
            repo.add_relation(source_uid="case_00001", relation_type="member_of", target_uid="alpha")
            repo.upsert_entity(uid="paper", type="paper", name="Paper")
            repo.add_relation(source_uid="paper", relation_type="member_of", target_uid="alpha")
            repo.add_relation(source_uid="paper", relation_type="uses_figure", target_uid="chart")
        projects = self.snapshot()

        def details(uid):
            return next(r["details"] for r in projects[uid]["simulations"] if r["uid"] == "case_00001")

        self.assertEqual(details("beta")["related_uids"], ["chart"])
        self.assertEqual(details("beta")["archive_path"], "/archive/first")
        self.assertEqual(details("alpha")["related_uids"], [])
        self.assertIsNone(details("alpha")["archive_path"])
