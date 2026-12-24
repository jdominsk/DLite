"""Folder review is limited to explicit metadata in a user-selected directory."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dlite.adapters.pool_packet import build_pool_packet
from dlite.menubar.folder_inspection import _path, inspect_folder


class FolderInspectionTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "pool"
        self.root.mkdir()
        self.db = self.root / "pool.db"
        self.marker = {"project_uid": "study", "machine": "polaris",
                       "pool_root": str(self.root), "pool_db": "pool.db"}
        self.manifest = {"pool_uid": "scan", "project_uid": "study", "machine": "polaris",
                         "run_root": str(self.root), "cases": [
                             {"case_id": "a", "input_path": "psi/alpha/input.toml"},
                             {"case_id": "b", "input_path": "psi/beta/input.toml"},
                         ]}

    def write(self, name, data):
        (self.root / name).write_text(json.dumps(data))

    def inspect(self):
        with patch("os.scandir", side_effect=AssertionError("Directory scan")):
            return inspect_folder(str(self.root), "polaris")

    def rejected(self):
        result = self.inspect()
        self.assertFalse(result["targets"], result)
        self.assertTrue(result["issues"])

    def legacy(self):
        self.write("datamak_pool.json", self.marker)
        self.write("pool_manifest.json", self.manifest)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE runs(case_id, input_path, job_id, status, stdout_log)")
            db.executemany("INSERT INTO runs VALUES (?, ?, ?, 'RUNNING', 'secret.log')", [
                ("a", "psi/alpha/input.toml", "12.server"), ("b", "psi/beta/input.toml", None)])

    def test_grand_metadata_declared_using_submission_alias(self):
        root = Path("/lus/grand/projects/scan")
        self.assertEqual(_path(root, "/grand/scan/case"), str(root / "case"))
        with self.assertRaises(ValueError):
            _path(root, "/grand/other/case")

    def test_legacy_pool_combines_matching_case_metadata_without_guessing_state(self):
        self.legacy()
        (self.root / "secret.log").write_text("private log contents")
        before = self.db.read_bytes()
        result = self.inspect()
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["project_uid"], "study")
        pool, a, b = result["targets"]
        self.assertEqual((pool["kind"], pool["uid"], pool["pool_db"]), ("pool", "scan", str(self.db)))
        self.assertEqual(a, {"kind": "simulation", "uid": "scan__a", "name": "a", "case_id": "a",
                             "pool_uid": "scan", "job_id": "12.server", "path": str(self.root / "psi/alpha"),
                             "input_path": "psi/alpha/input.toml"})
        self.assertEqual(b["uid"], "scan__b")
        self.assertNotIn("job_id", b)
        self.assertNotIn("RUNNING", json.dumps(result))
        self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(self.db.read_bytes(), before)
        self.assertFalse((self.root / "pool.db-shm").exists())

    def test_canonical_packet_keeps_authoritative_worker_uid_and_project_link(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE cases(case_id, out_dir)")
            db.execute("INSERT INTO cases VALUES ('a', 'cases/a')")
        packet = build_pool_packet(self.root, uid="scan", project_uid="study")
        packet["entities"].append({"uid": "run_a", "type": "simulation", "name": "Run A",
                                    "path": str(self.root / "cases/a"), "metadata": {"case_id": "a", "code": "gx"}})
        packet["relations"].append({"source_uid": "run_a", "relation_type": "member_of", "target_uid": "scan"})
        self.write("datamak_lite.json", packet)
        result = self.inspect()
        self.assertEqual(result["project_uid"], "study")
        pool, case = result["targets"]
        self.assertEqual(pool["uid"], case["pool_uid"])
        self.assertEqual((case["uid"], case["code"], case["name"]), ("run_a", "gx", "Run A"))

    def test_database_only_requires_an_explicit_pool_and_unique_case(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE runs(pool_uid, case_id, case_dir)")
            db.execute("INSERT INTO runs VALUES (NULL, 'a', 'cases/a')")
        self.rejected()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE runs SET pool_uid='scan'")
        self.assertEqual([item["uid"] for item in self.inspect()["targets"]], ["scan", "scan__a"])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO runs VALUES ('other', 'b', 'cases/b')")
        self.rejected()

    def test_standalone_packet_needs_no_assumed_project_or_pool(self):
        entity = {"type": "simulation", "uid": "run", "name": "Single", "path": str(self.root),
                  "metadata": {"machine": "polaris", "input_path": "input.toml"}}
        packet = {"root_uid": "run", "entities": [entity]}
        self.write("datamak_lite.json", packet)
        result = self.inspect()
        self.assertIsNone(result["project_uid"])
        self.assertEqual(result["targets"], [{"kind": "simulation", "uid": "run", "name": "Single",
                                              "path": str(self.root), "input_path": "input.toml"}])
        packet["entities"].append({"type": "project", "uid": "study"})
        packet["relations"] = [{"source_uid": "run", "target_uid": "study", "relation_type": "member_of"}]
        self.write("datamak_lite.json", packet)
        self.assertEqual(self.inspect()["project_uid"], "study")

    def test_inconsistent_identities_never_create_candidates(self):
        self.legacy()
        for change in ({"project_uid": "other"}, {"machine": "aurora"}, {"pool_uid": "other"},
                       {"pool_root": "/somewhere"}, {"pool_db": "../pool.db"}):
            with self.subTest(change=change):
                self.write("datamak_pool.json", {**self.marker, **change})
                self.rejected()
        self.write("datamak_pool.json", self.marker)
        for other in ("psi/other/input.toml", "../input.toml", "/unrelated/secret.in"):
            self.write("pool_manifest.json", {**self.manifest, "cases": [{"case_id": "a", "input_path": other}]})
            self.rejected()
        self.write("pool_manifest.json", self.manifest)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO runs SELECT * FROM runs WHERE case_id='a'")
        self.rejected()

    def test_declared_files_must_be_regular_bounded_and_unambiguous(self):
        self.rejected()
        packet = self.root / "datamak_lite.json"
        for data in ("not JSON", '{"root_uid":"a","root_uid":"b"}', " " * (1024 * 1024 + 1)):
            packet.write_text(data)
            self.rejected()
        packet.unlink()
        self.write("pool_manifest.json", self.manifest)
        self.db.symlink_to(self.root / "pool_manifest.json")
        self.rejected()
        alias = self.root.parent / "link"
        alias.symlink_to(self.root)
        for root in (alias, self.root / "../pool", Path("relative"), self.root / "missing"):
            self.assertTrue(inspect_folder(str(root), "polaris")["issues"])

    def test_limits_and_multiple_worker_tables_prevent_partial_recovery(self):
        self.legacy()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executemany("INSERT INTO runs(case_id, input_path) VALUES (?, ?)",
                           [(str(i), f"cases/{i}/input.toml") for i in range(513)])
        self.rejected()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM runs WHERE case_id NOT IN ('a', 'b')")
            db.execute("CREATE TABLE cases(case_id, out_dir)")
        self.rejected()
