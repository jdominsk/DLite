"""Replay real sidecar imports into a disposable catalog and read the resulting evidence."""
import json
import tempfile
import unittest
from pathlib import Path

from dlite.core.entity_evidence import entity_evidence
from dlite.core.packet import import_packet
from dlite.core.project_read import CatalogSource
from dlite.core.repository import LiteRepository


EARLY = "2026-01-01T13:00:00Z"
CURRENT = "2026-01-01T14:00:00Z"
LATER = "2026-01-01T15:00:00Z"


class RestartProvenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.packet = root / "packet.json"
        self.source = CatalogSource(root / "test.sqlite", "project", {})
        self.repo = LiteRepository(self.source.database)
        self.addCleanup(self.repo.close)
        self.repo.upsert_entity(uid="project", type="project", name="Project")
        self.repo.upsert_entity(uid="run", type="simulation", name="Run", status="running")
        self.repo.add_relation(source_uid="run", relation_type="member_of", target_uid="project")
        self.current = {"job_id": "222", "checked_at": CURRENT, "attempt_id": "B",
                        "checkpoint_path": "/run/B/restart.nc", "saved_step": 100}

    def apply(self, metadata, status="running", **sections):
        run = {"uid": "run", "type": "simulation", "name": "Run", "status": status, "metadata": metadata}
        self.packet.write_text(json.dumps({"schema_version": 2, "entities": [run], **sections}))
        import_packet(self.repo, self.packet)

    def metadata(self):
        return json.loads(self.repo.get_entity("run")["metadata_json"])

    def restart(self):
        return entity_evidence(self.source, "run", "restart")

    def history(self):
        return [json.loads(row[0]) for row in self.repo.conn.execute(
            "SELECT metadata_json FROM event WHERE event_type='checkpoint_superseded' ORDER BY id")]

    def test_old_equal_undated_and_preparation_receipts_keep_the_current_attempt(self):
        self.apply({**self.current, "started_at": CURRENT})
        for stamp, status in ((EARLY, "failed"), (CURRENT, "running"), (None, "running"), (LATER, "prepared")):
            with self.subTest(stamp=stamp, status=status):
                self.apply({"job_id": "111", "attempt_id": "A", "started_at": EARLY,
                            "saved_step": 10, "checkpoint_path": "/run/A/restart.nc",
                            "code": "GX", "checked_at": stamp}, status=status)
                read = self.restart()
                self.assertEqual((read["status"], read["observed_at"]), ("running", CURRENT))
                self.assertEqual((read["job_id"], read["attempt_id"], read["saved_step"], read["checkpoint_path"]),
                                 ("222", "B", 100, "/run/B/restart.nc"))
                self.assertEqual(self.metadata()["started_at"], CURRENT)
                self.assertEqual(self.metadata()["code"], "GX")
        self.assertEqual(self.history(), [])

    def test_protected_progress_replay_preserves_review_and_checkpoint(self):
        self.apply({
            **self.current, "last_progress_check_utc": CURRENT, "completed_step": 125,
            "remote_status_sync": {"local_status": "running", "observed_at": CURRENT, "job_id": "222"},
            "status_review": {"job_id": "222", "status": "running", "reviewed_at": LATER},
            "status_disposition": "put_aside", "target_machine": "aurora", "machine": "WEST",
            "custom_key": "keep",
        })
        before = dict(self.repo.get_entity("run"))
        changes = self.repo.conn.total_changes
        for stamp in (CURRENT, EARLY):
            self.apply({"last_progress_check_utc": stamp, "job_id": "222", "attempt_id": "B",
                        "completed_step": 5, "saved_step": 4, "checkpoint_path": "/old",
                        "status_disposition": "accepted_failure", "status_review": {}})
            self.assertEqual(dict(self.repo.get_entity("run")), before)
            self.assertEqual(self.repo.conn.total_changes, changes)
            self.assertEqual(self.history(), [])

    def test_new_job_replaces_nested_identity_and_retains_previous_checkpoint_once(self):
        old = {**self.current, "scheduler": {"current_job_id": "222", "checked_at": CURRENT, "queue": "debug"},
               "slurm_job_id": "222", "started_at": EARLY}
        self.apply(old)
        newer = {"job_id": "333", "checked_at": LATER}
        self.apply(newer)
        read = self.restart()
        self.assertEqual((read["job_id"], read["observed_at"]), ("333", LATER))
        for key in ("attempt_id", "checkpoint_path", "saved_step"):
            self.assertIsNone(read[key])
        self.assertNotIn("started_at", self.metadata())
        self.assertNotIn("slurm_job_id", self.metadata())
        self.assertEqual(self.metadata()["scheduler"]["queue"], "debug")
        self.assertNotIn("current_job_id", self.metadata()["scheduler"])
        changes = self.repo.conn.total_changes
        self.apply(newer)
        self.assertEqual(self.repo.conn.total_changes, changes)
        previous, = self.history()
        self.assertEqual((previous["job_id"], previous["attempt_id"], previous["checkpoint_path"],
                          previous["saved_step"]), ("222", "B", "/run/B/restart.nc", 100))

    def test_nested_job_replaces_top_level_and_new_attempt_can_reset_step(self):
        self.apply({**self.current, "pbs_job_id": "222"})
        self.apply({"scheduler": {"job_id": "333", "checked_at": LATER}, "attempt_id": "C", "saved_step": 2})
        read = self.restart()
        self.assertEqual((read["job_id"], read["attempt_id"], read["saved_step"]), ("333", "C", 2))
        self.assertIsNone(read["checkpoint_path"])
        self.assertNotIn("pbs_job_id", self.metadata())

    def test_another_attempt_in_the_same_job_does_not_inherit_progress(self):
        self.apply(self.current)
        self.apply({"job_id": 222, "attempt_id": "C", "checked_at": LATER})
        read = self.restart()
        self.assertEqual((read["job_id"], read["attempt_id"]), ("222", "C"))
        self.assertIsNone(read["saved_step"])
        self.assertIsNone(read["checkpoint_path"])

    def test_fresh_scheduler_check_cannot_promote_old_progress(self):
        self.apply(self.current)
        self.apply({"checked_at": LATER, "job_id": "222", "last_progress_check_utc": EARLY,
                    "attempt_id": "A", "started_at": EARLY, "checkpoint_path": "/old/restart", "saved_step": 10})
        read = self.restart()
        self.assertEqual((read["observed_at"], read["attempt_id"], read["saved_step"], read["checkpoint_path"]),
                         (LATER, "B", 100, "/run/B/restart.nc"))
        self.assertNotIn("started_at", self.metadata())
        self.assertEqual(self.history(), [])

    def test_status_only_nested_check_keeps_identity(self):
        old = dict(self.current)
        old["scheduler"] = {"current_job_id": old.pop("job_id"), "queue": "debug"}
        self.apply(old)
        self.apply({"scheduler": {"checked_at": LATER}})
        self.assertEqual(self.restart()["job_id"], "222")
        self.assertEqual(self.restart()["saved_step"], 100)
        self.assertEqual(self.metadata()["scheduler"]["queue"], "debug")

    def test_new_remote_observation_uses_exact_status_label(self):
        self.apply(self.current)
        self.apply({"remote_status_sync": {"local_status": "RUNNING", "job_id": "333",
                                           "observed_at": LATER}}, status="RUNNING")
        read = self.restart()
        self.assertEqual((read["job_id"], read["observed_at"]), ("333", LATER))
        self.assertIsNone(read["checkpoint_path"])

    def test_history_and_current_record_roll_back_together(self):
        self.apply(self.current)
        self.repo.conn.execute("BEGIN")
        self.apply({"job_id": "333", "checked_at": LATER})
        self.assertEqual(len(self.history()), 1)
        self.repo.conn.rollback()
        self.assertEqual(self.metadata(), self.current)
        self.assertEqual(self.history(), [])

    def test_status_only_then_partial_progress_cannot_create_a_fictitious_pair(self):
        self.apply({**self.current, "checked_at": EARLY})
        self.apply({"job_id": 222, "checked_at": CURRENT})
        self.assertEqual(self.restart()["saved_step"], 100)
        self.assertEqual(self.history(), [])
        self.apply({"job_id": "222", "checked_at": LATER, "checkpoint_path": "/run/B/next.nc"})
        self.assertEqual(self.restart()["checkpoint_path"], "/run/B/next.nc")
        self.assertIsNone(self.restart()["saved_step"])
        self.assertEqual(self.history()[0]["saved_step"], 100)

    def test_dashboard_ownership_allows_only_newer_progress_for_the_same_attempt(self):
        sync = {"local_status": "running", "job_id": "222", "observed_at": CURRENT}
        self.apply({**self.current, "remote_status_sync": sync})
        for job, stamp in (("111", LATER), ("222", EARLY)):
            self.apply({"job_id": job, "checked_at": stamp, "saved_step": 10}, status="failed")
            self.assertEqual(self.restart()["saved_step"], 100)
        self.apply({"job_id": "222", "attempt_id": "B", "last_progress_check_utc": LATER,
                    "checkpoint_path": "/run/B/next.nc", "saved_step": 150}, status="unknown")
        self.assertEqual(self.restart()["saved_step"], 150)
        self.assertEqual(self.metadata()["remote_status_sync"], sync)
        self.assertEqual(self.restart()["status"], "running")

    def test_stale_details_keep_matching_artifacts_metrics_and_restart_links(self):
        self.repo.upsert_entity(uid="origin", type="simulation", name="Origin")
        def details(step):
            return dict(artifacts=[{"entity_uid": "run", "kind": "restart_file", "path": "/shared/restart",
                                    "metadata": {"saved_step": step}}],
                        metrics=[{"entity_uid": "run", "name": "saved_step", "value": step}],
                        relations=[{"source_uid": "run", "target_uid": "origin", "relation_type": "restarts_from",
                                    "metadata": {"external_target": True, "saved_step": step}}])
        self.apply(self.current, **details(100))
        earlier = details(10)
        earlier["artifacts"].append({"entity_uid": "run", "kind": "restart_file", "path": "/old/restart"})
        self.apply({"checked_at": EARLY, "job_id": "111"}, **earlier)
        entity_id = self.repo.get_entity("run")["id"]
        files = {r["path"]: json.loads(r["metadata_json"]) for r in self.repo.artifacts_for_entity(entity_id)}
        self.assertIn("/old/restart", files)
        self.assertEqual(files["/shared/restart"]["saved_step"], 100)
        self.assertEqual(self.repo.metrics_for_entity(entity_id)[0]["value"], 100)
        link, = [r for r in self.repo.outgoing_relations(entity_id) if r["relation_type"] == "restarts_from"]
        self.assertEqual(json.loads(link["metadata_json"])["saved_step"], 100)
