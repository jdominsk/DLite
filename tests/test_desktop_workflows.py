"""Single-run desktop walkthrough and project-scoped imports, entirely local."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dlite.cli import build_parser
from dlite.core.doctor import diagnose
from dlite.core.repository import LiteRepository
from dlite.core.user_config import load_user_index, save_user_index
from dlite.menubar.status_sync_plan import resolve_plan


class DesktopWorkflows(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "registry"
        env = patch.dict(os.environ, clear=True, HOME=str(self.root), CODEX_HOME=str(self.root / ".codex"),
                         DLITE_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.parser = build_parser()
        self.profile = self.root / "profile.json"
        self.profile.write_text(json.dumps(dict(schema_version=1, project_uid="trial", project_name="Trial",
                                                database="catalog.sqlite")))
        self.db = self.root / "catalog.sqlite"
        self.packet = self.root / "datamak_lite.json"
        self.run = dict(uid="example-run", name="Example", type="simulation", status="INTERRUPTED",
                        metadata=dict(saved_step=37, completed_step=43, checkpoint_path=str(self.root / "state.chk")))
        self.member = dict(source_uid="example-run", relation_type="member_of", target_uid="trial",
                           metadata={"external_target": True})

    def cli(self, *args, error=False):
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            parsed = self.parser.parse_args(list(map(str, args)))
            if error:
                with self.assertRaises(SystemExit):
                    parsed.func(parsed)
                self.assertIn("ERROR:", errors.getvalue())
                return errors.getvalue()
            parsed.func(parsed)
        return output.getvalue()

    def checks(self, *args):
        with patch("subprocess.run", side_effect=AssertionError("unexpected process")):
            raw = self.cli("doctor", *args)
        self.assertNotIn(str(self.root), raw)
        self.assertNotIn("example-run", raw)
        self.assertNotIn("state.chk", raw)
        report = json.loads(raw)
        self.assertFalse(report["live_checked"])
        return {item["key"]: item for item in report["checks"]}

    def write_packet(self, *relations, **extra):
        self.packet.write_text(json.dumps(dict(schema_version=2, entities=[self.run], relations=relations, **extra)))

    def test_walkthrough_distinguishes_catalog_evidence_from_file_availability(self):
        self.cli("refresh-project", self.profile)
        (self.root / "input.txt").write_text("test input")
        self.write_packet(self.member, artifacts=[dict(entity_uid="example-run", kind="input", path="input.txt")])
        uid = json.loads(self.cli("find-projects", "Trial"))["matches"][0]["uid"]
        project = ["--project-uid", uid]
        command = ["import-packet", *project, self.packet]
        before = self.db.read_bytes()
        preview = json.loads(self.cli(*command, "--dry-run"))
        self.assertEqual((preview["state"], preview["database"]), ("preview", str(self.db)))
        self.assertEqual(before, self.db.read_bytes())
        self.assertEqual(json.loads(self.cli(*command))["state"], "imported")
        saved = self.db.read_bytes()
        self.cli(*command)
        run, = json.loads(self.cli("find-runs", *project))["runs"]
        self.assertEqual(run["status"], "INTERRUPTED")
        select = [*project, "--entity", run["uid"]]
        files = json.loads(self.cli("entity-evidence", *select, "--topic", "files"))
        self.assertTrue(Path(files["items"][0]["path"]).is_file())
        evidence = json.loads(self.cli("entity-evidence", *select, "--topic", "restart"))
        self.assertEqual((evidence["saved_step"], evidence["completed_step"]), (37, 43))
        self.assertFalse(Path(evidence["checkpoint_path"]).exists())
        self.assertEqual(self.checks(*select)["restart"]["state"], "unknown")
        self.assertIn("input.txt", self.cli("report", *select))
        self.assertEqual(self.db.read_bytes(), saved)

    def test_setup_checks_never_initialize_or_change_local_instructions(self):
        self.assertEqual(self.checks()["registry"]["state"], "attention")
        self.assertFalse(self.home.exists())
        for name in ("dlite", "dlite-audit"):
            entry = self.root / ".codex/skills" / name / "SKILL.md"
            entry.parent.mkdir(parents=True)
            entry.write_text("personal additions")
            self.assertEqual(self.checks()["skills"]["state"], "unknown" if name == "dlite" else "ok")
            self.assertEqual(entry.read_text(), "personal additions")
        self.home.mkdir()
        index = self.home / "projects.json"
        index.write_text("{")
        self.assertEqual(self.checks()["registry"]["state"], "attention")
        self.assertEqual(index.read_text(), "{")

    def test_updated_app_distinguishes_an_older_checkout_from_a_missing_one(self):
        self.cli("refresh-project", self.profile)
        checkout = self.root / "assistant-checkout"
        os.environ["DLITE_ROOT"] = str(checkout)
        before = self.db.read_bytes()

        def installation():
            with patch("subprocess.run", side_effect=AssertionError("unexpected process")):
                result = diagnose("trial", checkout=checkout)
            self.assertNotIn(str(self.root), json.dumps(result))
            checks = {item["key"]: item for item in result["checks"]}
            self.assertEqual(checks["catalog"]["state"], "ok")
            return checks["installation"]

        self.assertIn("locate", installation()["action"])
        (checkout / "dlite/core").mkdir(parents=True)
        (checkout / "dlite/cli.py").touch()
        older = installation()
        self.assertEqual(older["state"], "attention")
        self.assertIn("update the existing", older["action"])
        self.assertIn("local changes", older["action"])
        self.assertIn("doctor", older["action"])
        self.assertFalse((checkout / "dlite/core/doctor.py").exists())
        (checkout / "dlite/core/doctor.py").touch()
        self.assertEqual(installation()["state"], "ok")
        self.assertEqual(before, self.db.read_bytes())

    def test_missing_private_and_moved_catalogs(self):
        project = ["--project-uid", "trial"]
        self.cli("register-project", self.profile)
        self.assertEqual(self.checks(*project)["catalog"]["state"], "attention")
        self.write_packet(self.member)
        self.cli("import-packet", *project, self.packet, error=True)
        self.assertFalse(self.db.exists())
        self.cli("refresh-project", self.profile)
        self.assertEqual(self.checks(*project, "--entity", "missing")["catalog"]["state"], "attention")
        index = load_user_index()
        index["projects"][0]["visibility"] = "private"
        save_user_index(index)
        with patch("dlite.core.project_read.ReadOnlyRepository", side_effect=AssertionError("private read")):
            self.assertEqual(self.checks(*project)["catalog"]["state"], "unknown")
        self.profile.write_text(json.dumps(dict(project_uid="trial", database="moved.sqlite")))
        self.assertEqual(self.checks(*project)["registration"]["state"], "attention")
        with self.assertRaises(ValueError):
            resolve_plan("trial")
        self.assertFalse((self.root / "moved.sqlite").exists())

    def test_scoped_import_cannot_upgrade_other_projects_in_a_legacy_catalog(self):
        self.cli("refresh-project", self.profile)
        with LiteRepository(self.db) as repo, repo.conn as db:
            repo.upsert_entity(uid="other", type="project", name="Other")
            db.execute("UPDATE entity SET type='campaign' WHERE type='project'")
            db.execute("PRAGMA user_version=0")
        before = self.db.read_bytes()
        self.write_packet(dict(self.member, metadata={"external_target": True, "target_type": "project"}))
        for options in (["--dry-run"], []):
            error = self.cli("import-packet", "--project-uid", "trial", self.packet, *options, error=True)
            self.assertIn("catalog-wide upgrade", error)
            self.assertEqual(before, self.db.read_bytes())

    def test_reject_foreign_shared_and_unassigned_packet_writes(self):
        self.cli("refresh-project", self.profile)
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="other", type="project", name="Trial")
            repo.upsert_entity(**self.run)
            repo.add_relation(source_uid="example-run", relation_type="member_of", target_uid="other")
            self.run["status"] = "RUNNING"
            command = ["import-packet", "--project-uid", "trial", self.packet]
            self.write_packet(self.member)
            for shared in (False, True):
                if shared:
                    repo.add_relation(**self.member)
                before = self.db.read_bytes()
                for options in ([], ["--dry-run"]):
                    self.assertIn("shared or outside", self.cli(*command, *options, error=True))
                self.assertEqual(before, self.db.read_bytes())
            self.run["uid"] = "new"
            self.write_packet()
            self.assertIn("direct member_of", self.cli(*command, error=True))
            self.write_packet(dict(self.member, source_uid="new", target_uid="other"))
            self.assertIn("another project", self.cli(*command, error=True))
            self.write_packet(dict(self.member, source_uid="new"), notes=[dict(relation_id=1, markdown_text="test")])
            self.assertIn("relation ID", self.cli(*command, error=True))
            self.assertEqual(before, self.db.read_bytes())
