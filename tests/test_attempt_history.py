"""Verified attempts, worker-only flags and restart evidence in a disposable catalog."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dlite.core.agent_read import MAX_RESPONSE_BYTES
from dlite.core.attempt_history import attempt_history
from dlite.core.entity_evidence import entity_evidence
from dlite.core.packet import import_packet
from dlite.core.project_read import CatalogSource
from dlite.core.repository import LiteRepository
from dlite.core.timing_evidence import TimingEvidence, record_timing
from dlite.core.user_config import save_user_index
from dlite.menubar import snapshot, status_sync
from dlite.menubar.status_sync_apply import apply_status_sync, preview_status_sync
from dlite.menubar.status_sync_plan import resolve_plan


class AttemptHistoryTests(unittest.TestCase):
    pool = "/pscratch/sd/u/user/scan"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name).resolve()
        self.db = self.config / "test.sqlite"
        self.source = CatalogSource(self.db, "study", {})
        save_user_index({"schema_version": 1, "projects": [{"uid": "study", "database": str(self.db)}]}, self.config)
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="study", type="project", name="Study")
            repo.upsert_entity(uid="pool", type="pool", name="Scan", path=self.pool, metadata={"pool_db": "pool.db"})
            repo.upsert_entity(uid="sim", type="simulation", name="Simulation", status="prepared",
                               path=self.pool + "/cases/a", metadata={"case_id": "a", "code": "AGIK-GK"})
            for uid, target in (("pool", "study"), ("sim", "study"), ("sim", "pool")):
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=target)
        # Keep test timestamps ahead of SQLite's catalog timestamp, even for
        # several observations saved within a single second.
        self.base = datetime.now(timezone.utc).replace(microsecond=0)
        clock = patch("dlite.menubar.status_sync_apply.datetime")
        clock.start().now.return_value = self.base + timedelta(hours=1)
        self.addCleanup(clock.stop)

    def stamp(self, seconds):
        return (self.base + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

    def remote(self, time, **fields):
        return {"pool_path": self.pool + "/pool.db", "run_dir": self.pool + "/cases/a", "case_id": "a",
                "status": "RUNNING", "job_id": "200", "job_state": "RUNNING", "attempt_id": 1,
                "observed_at": self.stamp(time), "status_at": self.stamp(time - 1), **fields}

    def save(self, row):
        plan = resolve_plan("study", self.config)
        result = preview_status_sync(plan, [row])
        self.assertEqual(result["recordable"], 1)
        saved = apply_status_sync(plan, result["preview"], config_dir=self.config)
        self.assertEqual(saved["recorded"], 1)

    def read(self):
        return entity_evidence(self.source, "sim", "restart")

    def historical_finish(self):
        with LiteRepository(self.db) as repo, repo.conn as conn:
            conn.execute("""UPDATE entity SET created_at=datetime(?, '-5 days'),
                            updated_at=datetime(?, '-1 day') WHERE uid='sim'""", (self.stamp(0), self.stamp(0)))
        end = self.stamp(-2 * 86400)
        return self.remote(0, status="SUCCESS", started_at=self.stamp(-2 * 86400 - 60), finished_at=end,
                           status_at=end, job_id=None, job_state=None, exit_code=0)

    def save_end(self, finish, **changes):
        fields = {"source": "worker_end", "source_path": finish["pool_path"], "case_id": "a",
                  "activity_at": finish["finished_at"], "observed_at": self.stamp(-60), "attempt_id": "1"}
        with LiteRepository(self.db) as repo, repo.conn as conn:
            conn.execute("BEGIN")
            record_timing(conn, repo.get_entity("sim"), TimingEvidence(**{**fields, **changes}))

    def test_rechecked_pool_finish_can_precede_a_catalog_edit(self):
        finish = self.historical_finish()
        plan = resolve_plan("study", self.config)
        self.assertIsNone(preview_status_sync(plan, [finish])["preview"])
        self.save_end(finish, observed_at=self.stamp(-100000))
        self.assertIsNone(preview_status_sync(plan, [finish])["preview"])
        self.save_end(finish)
        self.save(finish)
        attempt, = self.read()["attempts"]
        self.assertEqual((attempt["status"], attempt["started_at"], attempt["finished_at"], attempt["exit_code"]),
                         ("SUCCESS", finish["started_at"], finish["finished_at"], 0))
        project, = snapshot.local_snapshot(self.base, self.config)["projects"]
        details = project["simulations"][0]["details"]
        self.assertEqual(details["activity_at"], finish["finished_at"])
        self.assertEqual(details["observed_at"], finish["observed_at"])
        self.assertGreater(details["updated_at"], details["activity_at"])
        self.assertIsNone(preview_status_sync(resolve_plan("study", self.config), [finish])["preview"])

    def test_catalog_edit_still_protects_ambiguous_completions_and_newer_work(self):
        finish = self.historical_finish()
        self.save_end(finish)
        plan = resolve_plan("study", self.config)
        for change in ({"exit_code": 1}, {"exit_code": None}, {"status_time_source": "updated_at"},
                       {"job_id": "500"}, {"attempt_id": 2}, {"case_id": None}, {"run_dir": None},
                       {"started_at": None}, {"finished_at": None}, {"status": "CRASHED"},
                       {"observed_at": self.stamp(-60)}, {"status_at": self.stamp(-100000)},
                       {"finished_at": self.stamp(-100000), "status_at": self.stamp(-100000)}):
            with self.subTest(change=change):
                self.assertIsNone(preview_status_sync(plan, [{**finish, **change}])["preview"])
        with LiteRepository(self.db) as repo:
            original = json.loads(repo.get_entity("sim")["metadata_json"])
            for fields in ({"checkpoint_path": "/saved"}, {"attempt_id": 2}, {"status_review": {}},
                           {"prepared_at": self.stamp(-300)}, {"status_observed_at": self.stamp(-200)},
                           {"start_time_utc": self.stamp(-100)}, {"scheduler": {"job_state": "PENDING"}},
                           {"scheduler": {"current_job_id": "201"}}):
                with self.subTest(fields=fields):
                    with repo.conn as conn:
                        conn.execute("UPDATE entity SET metadata_json=? WHERE uid='sim'", (json.dumps(original | fields),))
                    self.assertIsNone(preview_status_sync(resolve_plan("study", self.config), [finish])["preview"])

    def test_conflicting_receipt_between_preview_and_apply_blocks_old_success(self):
        finish = self.historical_finish()
        self.save_end(finish)
        plan = resolve_plan("study", self.config)
        preview = preview_status_sync(plan, [finish])["preview"]
        self.save_end(finish, attempt_id="2", activity_at=self.stamp(-500))
        saved = apply_status_sync(plan, preview, config_dir=self.config)
        self.assertEqual((saved["recorded"], saved["skipped"]), (0, 1))
        with LiteRepository(self.db) as repo:
            self.assertEqual(repo.get_entity("sim")["status"], "prepared")

    def test_hourly_check_exposes_worker_warning_then_records_finish_and_stops_polling(self):
        args = SimpleNamespace(action="poll", source="database", project_uid="study", config_dir=self.config)
        warning = self.remote(5, job_id=None, job_state=None)
        finish = self.remote(10, status="SUCCESS", job_state=None, completed_step=50)
        with (patch.object(status_sync, "connection_options", return_value=()),
              patch.object(status_sync.subprocess, "run") as ssh):
            ssh.return_value = SimpleNamespace(returncode=0, stdout=json.dumps({
                "observations": [], "reported_active": [warning], "checked": 1,
                "skipped": 1, "unreadable_pools": 0}))
            result = status_sync.run(args)
            self.assertEqual(result["reported_active"][0]["uid"], "sim")
            self.assertEqual(self.read()["status"], "prepared")
            ssh.return_value.stdout = json.dumps({"observations": [finish], "checked": 1,
                                                  "skipped": 0, "unreadable_pools": 0})
            self.assertEqual(status_sync.run(args)["recorded"], 1)
            self.assertEqual(status_sync.run(args)["checked"], 0)
            self.assertEqual(ssh.call_count, 2)
        project, = snapshot.local_snapshot(self.base + timedelta(minutes=5), self.config)["projects"]
        run, = project["simulations"]
        attempt, = run["details"]["attempts"]
        self.assertEqual((run["status"], attempt["completed_step"]), ("SUCCESS", 50))

    def test_checkpoint_and_completed_step_are_distinct_and_retries_get_their_own_row(self):
        self.save(self.remote(2, started_at=self.stamp(1), checkpoint_path="/case/one", saved_step=30,
                              completed_step=40))
        self.save(self.remote(4, status_at=self.stamp(1), progress_at=self.stamp(3), completed_step=48))
        first, = self.read()["attempts"]
        self.assertEqual((first["started_at"], first["saved_step"], first["completed_step"]),
                         (self.stamp(1), 30, 48))
        self.save(self.remote(6, status="INTERRUPTED", job_id=None, job_state=None, exit_code=0,
                              stop_reason="Wall time", finished_at=self.stamp(5),
                              checkpoint_path="/case/stop", saved_step=48))
        stopped = self.read()
        self.assertEqual((stopped["saved_step"], stopped["completed_step"]), (48, 48))
        first, = stopped["attempts"]
        self.assertEqual((first["status"], first["job_id"], first["stop_reason"], first["exit_code"]),
                         ("INTERRUPTED", "200", "Wall time", 0))
        self.assertEqual((first["started_at"], first["finished_at"]), (self.stamp(1), self.stamp(5)))
        self.save(self.remote(8, attempt_id=2, started_at=self.stamp(7)))
        self.save(self.remote(10, attempt_id=3, started_at=self.stamp(9)))
        latest = self.read()
        self.assertIsNone(latest["checkpoint_path"])
        self.assertIsNone(latest["saved_step"])
        self.assertNotIn("completed_step", latest)
        self.assertEqual([a["attempt_id"] for a in latest["attempts"]], ["3", "2", "1"])
        self.assertEqual(latest["attempts"][-1], first)
        for key in ("stop_reason", "saved_step", "completed_step", "finished_at", "checkpoint_path", "exit_code"):
            self.assertNotIn(key, latest["attempts"][0])

    def test_terminal_attempt_without_job_does_not_inherit_a_different_job(self):
        self.save(self.remote(2, checkpoint_path="/a", saved_step=50))
        self.save(self.remote(6, status="SUCCESS", job_id=None, job_state=None, attempt_id=2, finished_at=self.stamp(5)))
        latest = self.read()
        self.assertIsNone(latest["job_id"])
        self.assertIsNone(latest["checkpoint_path"])
        self.assertNotIn("job_id", latest["attempts"][0])
        self.assertEqual(latest["attempts"][1]["job_id"], "200")

    def test_constant_worker_start_clock_can_report_confirmed_advancement_only(self):
        self.save(self.remote(2, started_at=self.stamp(1), completed_step=17, checkpoint_path="/fresh", saved_step=14))
        self.save(self.remote(4, status_at=self.stamp(1), completed_step=25, checkpoint_path="/old", saved_step=12))
        self.save(self.remote(6, status_at=self.stamp(1), completed_step=19))
        self.save(self.remote(8, status_at=self.stamp(1), completed_step=30, progress_at=self.stamp(3)))
        latest = self.read()
        self.assertEqual((latest["completed_step"], latest["saved_step"], latest["checkpoint_path"]),
                         (25, 14, "/fresh"))
        self.assertEqual(len(latest["attempts"]), 1)
        project, = snapshot.local_snapshot(self.base + timedelta(minutes=5), self.config)["projects"]
        details = project["simulations"][0]["details"]
        self.assertEqual(details["activity_at"], self.stamp(4))
        self.assertEqual(details["observed_at"], self.stamp(8))

    def test_stale_replayed_or_undated_evidence_does_not_regress_progress(self):
        self.save(self.remote(4, completed_step=101, saved_step=90, checkpoint_path="/b"))
        plan = resolve_plan("study", self.config)
        for row in (self.remote(4), self.remote(6, attempt_id=2, status_at=self.stamp(2)),
                    self.remote(6, attempt_id=2, status_at=None), self.remote(6, job_id="100", status_at=self.stamp(1)),
                    self.remote(6, started_at=self.stamp(7)), self.remote(6, status="SUCCESS", job_id=None,
                    started_at=self.stamp(5), finished_at=self.stamp(1))):
            self.assertIsNone(preview_status_sync(plan, [row])["preview"])
        self.save(self.remote(8, completed_step=11, saved_step=10, checkpoint_path="/a", progress_at=self.stamp(2)))
        self.save(self.remote(10, completed_step=2, saved_step=2, status_at=None))
        latest = self.read()
        self.assertEqual((latest["completed_step"], latest["saved_step"], latest["checkpoint_path"]), (101, 90, "/b"))
        self.assertEqual(len(latest["attempts"]), 1)

    def test_worker_activity_is_preview_only_and_requires_fresh_unique_evidence(self):
        plan = resolve_plan("study", self.config)
        before = self.db.read_bytes()
        row = self.remote(5, job_id=None, job_state=None, completed_step=12)
        result = preview_status_sync(plan, [], checked=1, skipped=1, reported_active=[row])
        self.assertIsNone(result["preview"])
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["reported_active"], [{"uid": "sim", "name": "Simulation", "attempt_id": "1",
                         "status": "RUNNING", "observed_at": self.stamp(5), "completed_step": 12}])
        for changed in ({"run_dir": "/unrelated"}, {"case_id": "other"}, {"pool_path": "/old/pool.db"},
                        {"status_at": None}, {"observed_at": self.stamp(-90000)}, {"status_at": self.stamp(-90000)},
                        {"status": "SUCCESS"}):
            self.assertFalse(preview_status_sync(plan, [], reported_active=[{**row, **changed}])["reported_active"])
        for known, reports in (([], [row, row]), ([self.remote(5)], [row])):
            conflict = preview_status_sync(plan, known, reported_active=reports)
            self.assertFalse(conflict["reported_active"])
            self.assertIsNone(conflict["preview"])
        self.assertEqual(before, self.db.read_bytes())
        self.assertEqual(self.read()["status"], "prepared")

    def test_history_has_no_poll_duplicates_and_compact_response_omits_oversized_history(self):
        self.save(self.remote(2, checkpoint_path="/" + "x" * MAX_RESPONSE_BYTES, saved_step=50))
        self.save(self.remote(4, attempt_id=2))
        trimmed = self.read()
        self.assertTrue(trimmed["attempts_omitted"])
        self.assertEqual([a["attempt_id"] for a in trimmed["attempts"]], ["2"])
        self.assertLess(len(json.dumps(trimmed)), MAX_RESPONSE_BYTES)
        for attempt in range(3, 8):
            self.save(self.remote(attempt * 2, attempt_id=attempt))
        latest = self.read()
        self.assertTrue(latest["attempts_omitted"])
        self.assertEqual(len(latest["attempts"]), 5)
        self.assertLess(len(json.dumps(latest)), MAX_RESPONSE_BYTES)
        with self.source.open() as repo:
            self.assertEqual(len(attempt_history(repo.conn, repo.get_entity("sim")["id"], limit=10)), 7)

    def test_attempt_and_status_updates_roll_back_together(self):
        with LiteRepository(self.db) as repo, repo.conn as conn:
            conn.execute("CREATE TRIGGER reject_write BEFORE UPDATE ON entity BEGIN SELECT RAISE(ABORT,'stop'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.save(self.remote(2, completed_step=5))
        with self.source.open() as repo:
            self.assertEqual(repo.get_entity("sim")["status"], "prepared")
            self.assertEqual(attempt_history(repo.conn, repo.get_entity("sim")["id"]), [])

    def test_dated_sidecar_progress_keeps_checkpoint_and_rejects_replay(self):
        self.save(self.remote(2, checkpoint_path="/a", saved_step=10))
        packet = self.config / "progress.json"
        with LiteRepository(self.db) as repo:
            for time, step in ((4, 13), (3, 11)):
                packet.write_text(json.dumps({"schema_version": 2, "entities": [{
                    "uid": "sim", "type": "simulation", "name": "Simulation", "status": "running",
                    "metadata": {"last_progress_check_utc": self.stamp(time), "completed_step": step,
                                 "attempt_id": 1, "job_id": "200"}}]}))
                import_packet(repo, packet)
        latest = self.read()
        self.assertEqual((latest["completed_step"], latest["saved_step"], latest["checkpoint_path"]), (13, 10, "/a"))
        attempt, = latest["attempts"]
        self.assertEqual((attempt["completed_step"], attempt["observed_at"]), (13, self.stamp(4)))


if __name__ == "__main__":
    unittest.main()
