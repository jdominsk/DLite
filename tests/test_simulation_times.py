"""Distinguish execution evidence from the clocks used for monitoring and catalog edits."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from dlite.core.project_metadata import STATUS_SYNC_OBSERVATION
from dlite.core.repository import LiteRepository
from dlite.core.simulation_times import execution_event, simulation_times
from dlite.core.timing_evidence import record_timing, TimingEvidence
from dlite.core.user_config import save_user_index
from dlite.menubar.snapshot import local_snapshot


class ClockTests(unittest.TestCase):
    row = {"status": "interrupted", "updated_at": "2025-12-20 15:09:45"}
    end = "2025-12-13T23:03:26Z"
    check = "2025-12-20T15:09:44Z"

    def test_pool_finish_is_unchanged_by_recheck_and_later_database_edit(self):
        sync = {"local_status": "interrupted", "status_at": self.end, "finished_at": self.end,
                "observed_at": self.check}
        metadata = {STATUS_SYNC_OBSERVATION: sync}
        times = simulation_times(self.row, metadata)
        self.assertEqual((times["activity_at"], times["observed_at"], times["updated_at"]),
                         (self.end, self.check, "2025-12-20T15:09:45Z"))
        sync.update(observed_at="2025-12-21T04:00:00Z")
        again = simulation_times(dict(self.row, updated_at="2025-12-22 13:00:00"), metadata)
        self.assertEqual(again["activity_at"], self.end)
        self.assertEqual(again["observed_at"], sync["observed_at"])
        self.assertEqual(again["updated_at"], "2025-12-22T13:00:00Z")

    def test_unknown_activity_stays_unknown_for_catalog_creation_and_checks(self):
        for m in ({}, {"checked_at": self.check}, {"last_progress_check_utc": self.check},
                  {"finished_at": "2200-01-01T12:00:00Z"}, {"started_at": "2025-12-15"},
                  {"start_time": 100.0, "t_end": 200}, {STATUS_SYNC_OBSERVATION: {
                      "local_status": "interrupted", "status_at": self.check, "status_time_source": "updated_at"}}):
            self.assertIsNone(simulation_times(self.row, m, attempts=[{"status": None}])["activity_at"])

    def test_nested_execution_and_time_zones(self):
        m = {"execution": {"started_at": "2025-12-13 22:55:00",
                           "finished_at": "2025-12-13T18:03:26-05:00"}}
        self.assertEqual(simulation_times(self.row, m)["activity_at"], self.end)
        self.assertEqual(execution_event("success", {"finished_at": "2025-12-13 23:03:26"})[0], self.end)
        self.assertEqual(execution_event("PENDING", {"source": "polaris", "status_at": self.end})[0], self.end)
        self.assertIsNone(execution_event("PENDING", {"status_at": self.end})[0])

    def test_retry_rejects_previous_finish_and_different_attempts(self):
        m = {"attempt_id": "2", "finished_at": self.end, STATUS_SYNC_OBSERVATION: {
            "local_status": "running", "attempt_id": "2", "observed_at": self.check}}
        self.assertIsNone(simulation_times(dict(self.row, status="running"), m, attempts=[
            {"attempt_id": "1", "finished_at": self.end, "status": "success"}])["activity_at"])

    def test_local_output_is_an_explicit_estimate_only_when_no_better_evidence_exists(self):
        metadata = {"remote_metadata": {"checked_at": self.check, "output_families": {
            "output": {"latest": {"modified_at": self.end}}}}}
        times = simulation_times(self.row, metadata)
        self.assertTrue(times["activity_estimated"])
        self.assertEqual(times["activity_at"], self.end)
        self.assertIsNone(times["observed_at"])
        metadata.update(last_attempt_end_utc="2025-12-13T22:59:00Z")
        times = simulation_times(self.row, metadata)
        self.assertFalse(times["activity_estimated"])
        self.assertEqual(times["activity_at"], metadata["last_attempt_end_utc"])

    def test_recovered_finish_beats_start_even_if_checked_later(self):
        m = {STATUS_SYNC_OBSERVATION: {"local_status": "interrupted", "observed_at": self.check,
                                      "started_at": "2025-12-13T22:00:00Z"}}
        recovered = {"activity_at": self.end, "activity_source": "Worker end time"}
        self.assertEqual(simulation_times(self.row, m, recovered=recovered)["activity_at"], self.end)
        recovered.update(estimated=True)
        self.assertEqual(simulation_times(self.row, m, recovered=recovered)["activity_at"],
                         "2025-12-13T22:00:00Z")


class TimingReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "project.sqlite"
        save_user_index({"schema_version": 1, "projects": [{"uid": "study", "database": str(self.db)}]}, self.root)
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="study", type="project", name="Study")
            repo.upsert_entity(uid="sim", type="simulation", name="Simulation", status="success",
                               path="/scratch/old", metadata={"case_id": "x"})
            repo.add_relation(source_uid="sim", relation_type="member_of", target_uid="study")
        self.receipt = TimingEvidence("worker_end", "/scratch/pool.db", ClockTests.end, ClockTests.check,
                                      job_id="12", attempt_id="1", case_id="x")

    def details(self):
        project, = local_snapshot(datetime.now(timezone.utc), self.root)["projects"]
        run, = project["simulations"]
        return run["details"]

    def test_durable_idempotent_timing_does_not_modify_entity_or_status(self):
        with LiteRepository(self.db) as repo, repo.conn as conn:
            row = repo.get_entity("sim")
            conn.execute("BEGIN IMMEDIATE")
            self.assertTrue(record_timing(conn, row, self.receipt))
            self.assertFalse(record_timing(conn, row, self.receipt))
            self.assertEqual(dict(row), dict(repo.get_entity("sim")))
            self.assertEqual(conn.execute("SELECT count(*) FROM event").fetchone()[0], 1)
        times = self.details()
        self.assertEqual((times["activity_at"], times["observed_at"]), (ClockTests.end, ClockTests.check))
        self.assertFalse(times["activity_estimated"])

    def test_estimate_never_sets_check_time_or_leaks_to_retry(self):
        with LiteRepository(self.db) as repo, repo.conn as conn:
            conn.execute("BEGIN IMMEDIATE")
            record_timing(conn, repo.get_entity("sim"), TimingEvidence("log", "run.log", ClockTests.end))
        self.assertTrue(self.details()["activity_estimated"])
        self.assertIsNone(self.details()["observed_at"])
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="sim", type="simulation", name="Simulation", status="running",
                               path="/scratch/old", metadata={"case_id": "x", "attempt_id": "2"})
        self.assertIsNone(self.details()["activity_at"])

    def test_receipt_may_fill_missing_timing_but_cannot_establish_a_current_job(self):
        with LiteRepository(self.db) as repo, repo.conn as conn:
            conn.execute("BEGIN IMMEDIATE")
            record_timing(conn, repo.get_entity("sim"), self.receipt)
        details = self.details()
        self.assertEqual(details["observed_at"], ClockTests.check)
        self.assertIsNone(details["job_id"])
        for job, attempt, expected in (("12", "1", ClockTests.check), ("12", "2", None), ("99", "1", None)):
            with self.subTest(job=job, attempt=attempt), LiteRepository(self.db) as repo:
                repo.upsert_entity(uid="sim", type="simulation", name="Simulation", status="success",
                                   path="/scratch/old", metadata={"case_id": "x", "job_id": job, "attempt_id": attempt})
                self.assertEqual(self.details()["observed_at"], expected)

    def test_reject_conflicts_and_rollback(self):
        with self.assertRaises(ValueError), LiteRepository(self.db) as repo, repo.conn as conn:
            row = repo.get_entity("sim")
            conn.execute("BEGIN IMMEDIATE")
            record_timing(conn, row, self.receipt)
            record_timing(conn, row, TimingEvidence("worker_end", "db", ClockTests.end, case_id="other"))
        self.assertIsNone(self.details()["activity_at"])
        with self.assertRaises(ValueError):
            TimingEvidence("worker_end", "db", ClockTests.check, ClockTests.end).fields()
        with self.assertRaises(ValueError):
            TimingEvidence("output", "field", ClockTests.end, ClockTests.check).fields()
