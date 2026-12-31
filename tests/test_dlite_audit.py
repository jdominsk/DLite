"""Exercise the distributed audit skill from a disposable research workspace."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from dlite.core.repository import LiteRepository
from dlite.core.timing_evidence import TimingEvidence, record_timing
from dlite.menubar.snapshot import local_snapshot
from tests.benchmarks.catalog import seed_catalog


SCRIPT = Path(__file__).resolve().parents[1] / "skills/dlite-audit/scripts/audit.py"


class AuditSkillTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.profile = seed_catalog(self.home, 6)
        self.db = self.home / "shared.sqlite"

    def read(self, *args, reject=False):
        env = dict(os.environ, DLITE_HOME=str(self.home), HOME=str(self.home), CODEX_HOME=str(self.home))
        proc = subprocess.run([sys.executable, "-B", SCRIPT, *args], cwd=self.home, env=env,
                              capture_output=True, text=True)
        if reject:
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertEqual(proc.stdout, "")
            return
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_shared_pool_and_recovered_end_are_review_only(self):
        with LiteRepository(self.db) as repo:
            repo.add_relation(source_uid="control", relation_type="member_of", target_uid="scan")
            repo.upsert_entity(uid="case_00006", name="Original", type="simulation", status="prepared",
                               path="/scratch/case", metadata={"case_id": "six"})
            with repo.conn as conn:
                conn.execute("BEGIN")
                record_timing(conn, repo.get_entity("case_00006"), TimingEvidence(
                    "worker_end", "/scratch/pool.db", "2020-01-01T16:00:00Z", "2020-01-04T16:00:00Z",
                    case_id="six", attempt_id="1"))
        before = {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
        summary = self.read("--project-uid", "beta")
        self.assertEqual(summary, self.read("--profile", self.profile))
        self.assertEqual(summary["simulations_checked"], 6)
        self.assertFalse(summary["live_checked"])
        self.assertEqual(summary["outside"]["pool_cases_outside"], 1)
        self.assertEqual(summary["outside"]["pool_cases_unassigned"], 0)
        self.assertEqual(summary["findings"]["prepared_with_worker_end"]["examples"], ["case_00006"])
        self.read("--project-uid", "beta", "--entity", "control", reject=True)
        item = self.read("--project-uid", "beta", "--entity", "case_00006")["simulation"]
        self.assertEqual((item["status"], item["activity_at"], item["observed_at"]),
                         ("prepared", "2020-01-01T16:00:00Z", "2020-01-04T16:00:00Z"))
        self.assertGreater(item["updated_at"], item["observed_at"])
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()})

    def test_legacy_scope_overlapping_flags_and_pagination(self):
        profile = self.home / "legacy.json"
        profile.write_text(json.dumps({"schema_version": 1, "project_uid": "test", "database": "legacy.db"}))
        with LiteRepository(self.home / "legacy.db") as repo:
            repo.upsert_entity(uid="test", name="Study", type="project")
            for i in range(11):
                repo.upsert_entity(uid=f"sim{i:02d}", type="run", name="Run", status="interrupted",
                                   metadata={"saved_step": 30, "completed_step": 10, "attempt_id": 2,
                                             "remote_status_sync": {"local_status": "interrupted", "attempt_id": 1}})
            repo.upsert_entity(uid="ok", type="run", name="Run", status="interrupted",
                               metadata={"saved_step": 0, "checkpoint_path": "/saved", "completed_step": 10})
        summary = self.read("--profile", profile)
        self.assertEqual((summary["scope"], summary["simulations_checked"], summary["flagged"]), ("legacy", 12, 11))
        self.assertIsNone(summary["outside"])
        self.assertEqual({k: v["count"] for k, v in summary["findings"].items()},
                         {"attempt_conflict": 11, "partial_checkpoint": 11, "saved_ahead_of_completed": 11})
        args = ("--profile", profile, "--finding", "partial_checkpoint")
        first = self.read(*args)
        second = self.read(*args, "--cursor", str(first["next_cursor"]))
        self.assertEqual([r["uid"] for r in first["items"] + second["items"]], [f"sim{i:02d}" for i in range(11)])
        self.assertIsNone(second["next_cursor"])

    def test_rejects_bare_database_missing_and_private_projects(self):
        self.read("--profile", self.db, reject=True)
        self.read("--project-uid", "unregistered", reject=True)
        self.profile.write_text(json.dumps({**json.loads(self.profile.read_text()), "visibility": "private"}))
        self.read("--profile", self.profile, reject=True)
        self.read("--project-uid", "beta", reject=True)

    def test_freshness_matches_dashboard_across_retries_and_review(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        checked = now.isoformat().replace("+00:00", "Z")
        with LiteRepository(self.db) as repo:
            def running(uid, attempt=1, **fields):
                repo.upsert_entity(uid=uid, type="simulation", name=uid, status="running", metadata={
                    "machine": "aurora", "job_id": "123", "attempt_id": attempt, **fields,
                })

            running("case_00001")
            running("case_00002")
            with repo.conn as conn:
                conn.execute("BEGIN")
                for uid in ("case_00001", "case_00002"):
                    record_timing(conn, repo.get_entity(uid),
                                  TimingEvidence("worker_check", "pool.db", observed_at=checked))
            # The job and path can stay the same across retries.
            running("case_00002", attempt=2, remote_status_sync={
                "local_status": "running", "attempt_id": 1, "observed_at": checked,
            })
            running("case_00003", last_status_check=checked)
            running("case_00004", status_disposition="put_aside", status_review={
                "status": "running", "current_job_id": "123", "reviewed_at": checked,
            })
        before = self.db.read_bytes()
        with patch.dict(os.environ, HOME=str(self.home), DLITE_HOME=str(self.home), CODEX_HOME=str(self.home)):
            project = next(p for p in local_snapshot(now, self.home)["projects"] if p["uid"] == "beta")
        shown = {s["uid"]: s for s in project["simulations"]}
        self.assertEqual([uid for uid, s in shown.items() if s["stale_activity"]], ["case_00002"])
        for uid in ("case_00001", "case_00002", "case_00003", "case_00004"):
            item = self.read("--project-uid", "beta", "--entity", uid)["simulation"]
            self.assertEqual(item["observed_at"], shown[uid]["details"]["observed_at"])
            self.assertEqual("stale_activity" in item["flags"], shown[uid]["stale_activity"])
            self.assertEqual("attempt_conflict" in item["flags"], uid == "case_00002")
        self.assertEqual(self.db.read_bytes(), before)

    def test_file_estimate_and_unreadable_metadata_do_not_establish_finishes(self):
        with LiteRepository(self.db) as repo, repo.conn as conn:
            conn.execute("BEGIN")
            record_timing(conn, repo.get_entity("case_00001"), TimingEvidence(
                "output", "/scratch/output", "2020-01-01T13:00:00Z"))
            conn.execute("UPDATE entity SET metadata_json='bad' WHERE uid='case_00006'")
        result = self.read("--project-uid", "beta")
        self.assertEqual(result["findings"]["invalid_metadata"]["examples"], ["case_00006"])
        self.assertEqual(result["findings"]["estimated_activity"]["examples"], ["case_00001"])
        self.assertNotIn("completed_without_activity_date", result["findings"])
        page = self.read("--project-uid", "beta", "--finding", "prepared_with_worker_end")
        self.assertEqual((page["total"], page["items"]), (0, []))
