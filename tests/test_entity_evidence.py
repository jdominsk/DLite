"""Scoped, read-only evidence on the disposable agent catalog."""
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dlite.core.entity_evidence import entity_evidence
from dlite.core.project_read import resolve_catalog
from dlite.core.repository import LiteRepository
from dlite.core.run_evidence import GX_FINGERPRINT_METHOD
from dlite.menubar.snapshot import local_snapshot
from tests.benchmarks.catalog import ARCHIVED, FAILED, NOW, RESTART, STALE, seed_catalog


class EntityEvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = temporary.name
        home = patch.dict(os.environ, HOME=root, CODEX_HOME=root, DLITE_HOME=root)
        home.start()
        self.addCleanup(home.stop)
        seed_catalog(Path(root), 5)
        self.source = resolve_catalog(project_uid="beta")
        self.db = self.source.database

    def test_failure_and_restart_are_references_only(self):
        with LiteRepository(self.db) as repo:
            repo.add_note(entity_uid=FAILED, markdown_text="private note" * 1000)
        before = self.db.read_bytes()
        failure = entity_evidence(self.source, FAILED, "failure")
        self.assertEqual(failure["status"], "failed")
        self.assertIsNone(failure["cause"])
        self.assertNotIn("private note", json.dumps(failure))
        self.assertEqual(failure["items"], [{"kind": "stderr_log", "path": f"/pscratch/fixture/{FAILED}/stderr.log"}])
        restart = entity_evidence(self.source, RESTART, "restart")
        self.assertEqual(restart["saved_step"], 500)
        self.assertEqual(restart["checkpoint_path"], f"/pscratch/fixture/{RESTART}/restart.nc")
        self.assertEqual(restart["items"], [{"kind": "restart_file", "path": restart["checkpoint_path"]}])
        for result in (failure, restart):
            self.assertFalse(result["live_checked"])
            self.assertIsNone(result["observed_at"])
            self.assertIsNone(result["next_cursor"])
        stale = entity_evidence(self.source, STALE, "failure")
        self.assertEqual((stale["observed_at"], stale["job_id"]), ("2026-01-01T00:00:00Z", "123"))
        self.assertEqual(stale["items"], [])
        self.assertEqual(before, self.db.read_bytes())

    def test_any_archive_status_is_visible_even_without_a_destination(self):
        for status, location in (("partial", "/archive/first"), ("My backup / round 2", "/archive/copy"),
                                 ("awaiting location", None)):
            with self.subTest(status=status):
                with LiteRepository(self.db) as repo:
                    repo.upsert_entity(uid="archive", type="hpss_archive_collection", name="Copy",
                                       status=status, path=location, metadata={
                                           "source_path": f"/pscratch/fixture/{ARCHIVED}",
                                           "exclude_restart_files": True})
                item, = entity_evidence(self.source, ARCHIVED, "archive")["items"]
                snapshot = local_snapshot(NOW, self.db.parent)
                project = next(p for p in snapshot["projects"] if p["uid"] == "beta")
                run = next(r for r in project["simulations"] if r["uid"] == ARCHIVED)
                machine, = snapshot["machines"]
                remote = {r["path"]: r for r in machine["storage"] if r["kind"] == "remote"}
                directory = remote[f"/pscratch/fixture/{ARCHIVED}"]
                archive, = [r for r in machine["storage"] if r["kind"] == "archive"]
                for record in (item, run["details"], directory, archive):
                    self.assertEqual(record["archive_status"], status)
                    self.assertEqual(record["archive_state"], "review")
                    self.assertEqual(record["archive_path"], location)
                self.assertEqual(item["archive_detail"], directory["archive_detail"])
                if status == "partial":
                    self.assertIn("only part", directory["archive_detail"])
                    self.assertIn("Restart files were excluded", directory["archive_detail"])
                self.assertEqual(remote[f"/pscratch/fixture/{FAILED}"]["archive_state"], "unarchived")
                self.assertEqual((machine["archive_records"], machine["archived_runs"]), (1, 0))
                self.assertIsNone(machine["known_archive_bytes"])

    def test_custom_status_cannot_confirm_or_displace_a_verified_archive(self):
        inventory = {"source_path": f"/pscratch/fixture/{ARCHIVED}", "directory_fingerprint": "a" * 64,
                     "fingerprint_method": GX_FINGERPRINT_METHOD}
        receipt = {**inventory, "archive_policy": "directory_snapshot", "verification_level": "FULL_INVENTORY",
                   "verification_completed_at_utc": "2026-01-03T00:00:00Z", "source_total_bytes": 100}
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid=ARCHIVED, type="simulation", name="Run", path=inventory["source_path"],
                               metadata={"latest_source_inventory": {
                                   **inventory, "observed_at_utc": "2026-01-04T00:00:00Z"}})
            repo.upsert_entity(uid="archive", name="Copy", type="hpss_archive_revision", status="verified",
                               path="/archive/full", metadata=receipt)
            repo.upsert_entity(uid="second", name="Second copy", type="hpss_archive_revision",
                               status="check after restore", path="/archive/second",
                               metadata={**receipt, "archive_recorded_at_utc": "2026-01-05T00:00:00Z"})
            repo.add_relation(source_uid="second", relation_type="member_of", target_uid="beta")
            repo.add_relation(source_uid=ARCHIVED, relation_type="archived_in", target_uid="second")
        evidence = entity_evidence(self.source, ARCHIVED, "archive")["items"]
        self.assertEqual({i["archive_uid"]: i["archive_state"] for i in evidence},
                         {"archive": "archived", "second": "review"})
        machine, = local_snapshot(NOW, self.db.parent)["machines"]
        self.assertEqual((machine["archive_records"], machine["archived_runs"]), (2, 1))
        self.assertEqual((machine["measured_archives"], machine["known_archive_bytes"]), (1, 100))
        remote = next(i for i in machine["storage"] if i["kind"] == "remote" and i["path"] == inventory["source_path"])
        self.assertEqual((remote["archive_state"], remote["archive_path"]), ("archived", "/archive/full"))

    def test_archive_verification_applies_to_recorded_inventory_only(self):
        original, = entity_evidence(self.source, ARCHIVED, "archive")["items"]
        self.assertEqual(original["archive_state"], "review")
        self.assertIs(original["exclude_restart_files"], True)
        self.assertIn("restart", original["archive_detail"])
        inventory = {"source_path": f"/pscratch/fixture/{ARCHIVED}",
                     "directory_fingerprint": "a" * 64, "fingerprint_method": GX_FINGERPRINT_METHOD}
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid=ARCHIVED, type="simulation", name="Run", path=inventory["source_path"],
                               metadata={"latest_source_inventory": {
                                   **inventory, "observed_at_utc": "2026-01-04T00:00:00Z"}})
            repo.upsert_entity(uid="archive", name="Copy", type="hpss_archive_revision", status="verified",
                               path="/archive/copy", metadata={
                                   **inventory, "archive_policy": "directory_snapshot",
                                   "verification_level": "FULL_INVENTORY",
                                   "verification_completed_at_utc": "2026-01-03T00:00:00Z"})
        result = entity_evidence(self.source, ARCHIVED, "archive")
        item, = result["items"]
        self.assertEqual(item["archive_state"], "archived")
        self.assertEqual(item["recorded_at"], "2026-01-03T00:00:00Z")
        self.assertFalse(result["live_checked"])

    def test_archive_matches_artifact_at_the_overridden_path(self):
        target = str(self.db.parent / "moved")
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="archive", name="Copy", type="hpss_archive_collection",
                               status="verified", path="/archive/copy", metadata={"exclude_restart_files": True})
            repo.add_relation(source_uid=ARCHIVED, relation_type="archived_in", target_uid="archive",
                              metadata={"hpss_path": target})
            repo.add_artifact(entity_uid=ARCHIVED, kind="hpss_archive_directory", path=target,
                              metadata={"source_path": f"/pscratch/fixture/{ARCHIVED}"})
        item, = entity_evidence(self.source, ARCHIVED, "archive")["items"]
        self.assertEqual(item["archive_path"], target)
        self.assertIn("excluded restart files", item["archive_detail"])

    def test_both_link_endpoints_must_be_visible(self):
        with LiteRepository(self.db) as repo:
            repo.add_relation(source_uid="control", relation_type="uses_input", target_uid="chart")
            repo.add_relation(source_uid="chart", relation_type="plots", target_uid="control")
            repo.upsert_entity(uid="other_archive", name="Other", type="hpss_archive_collection",
                               status="verified", path="/archive/other")
            repo.add_relation(source_uid="other_archive", relation_type="member_of", target_uid="alpha")
            repo.add_relation(source_uid=ARCHIVED, relation_type="archived_in", target_uid="other_archive")
        link = {"source_uid": "chart", "relation_type": "plots", "target_uid": ARCHIVED}
        self.assertEqual(entity_evidence(self.source, "chart", "lineage")["items"], [link])
        incoming = entity_evidence(self.source, ARCHIVED, "lineage")["items"]
        self.assertIn(link, incoming)
        self.assertNotIn("other_archive", json.dumps(incoming))
        archive, = entity_evidence(self.source, ARCHIVED, "archive")["items"]
        self.assertEqual(archive["archive_uid"], "archive")

    def test_bounded_pages_distinguish_plans(self):
        with LiteRepository(self.db) as repo:
            for i in range(10):
                repo.add_artifact(entity_uid="chart", kind="image", path=str(self.db.parent / str(i)))
            repo.add_artifact(entity_uid="chart", kind="pdf", path=str(self.db.parent / "chart.pdf"),
                              metadata={"planned": True})
        page = entity_evidence(self.source, "chart", "files")
        self.assertEqual(len(page["items"]), 10)
        self.assertEqual(page["next_cursor"], 10)
        last = entity_evidence(self.source, "chart", "files", cursor=page["next_cursor"])
        item, = last["items"]
        self.assertTrue(item["planned"])
        self.assertNotIn(item, page["items"])
        self.assertIsNone(last["next_cursor"])

    def test_invalid_selectors_are_rejected(self):
        for uid in ("control", "missing"):
            with self.assertRaisesRegex(ValueError, "Unknown entity in project"):
                entity_evidence(self.source, uid, "failure")
        with self.assertRaises(ValueError):
            entity_evidence(resolve_catalog(self.db), ARCHIVED, "archive")
        with self.assertRaises(ValueError):
            entity_evidence(self.source, ARCHIVED, "archive", cursor=-1)
        with self.assertRaises(ValueError):
            entity_evidence(self.source, ARCHIVED, "unknown_topic")
