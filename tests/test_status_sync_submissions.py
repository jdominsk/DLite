from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dlite.menubar.status_sync_submissions import choose_submission, lookup_submissions


class SubmissionLookupTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        environment = patch.dict(os.environ, DLITE_HOME=str(self.home))
        environment.start()
        self.addCleanup(environment.stop)
        self.db = self.home / "operations.sqlite"
        self.target = {"target_uid": "pool_1", "target_kind": "pool", "root": str(self.home / "run")}

    def save(self, rows):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE submissions(machine TEXT, scheduler TEXT, project_uid TEXT, "
                       "target_uid TEXT, target_kind TEXT, root TEXT, job_id TEXT, submitted_at TEXT, "
                       "dependency TEXT, nodes INTEGER, walltime TEXT, PRIMARY KEY(machine,scheduler,job_id))")
            for row in rows:
                record = {**self.target, "machine": "aurora", "scheduler": "pbs", "project_uid": "study",
                          "submitted_at": "2026-12-22T06:14:41Z", "dependency": None, **row}
                db.execute("INSERT INTO submissions VALUES (:machine,:scheduler,:project_uid,:target_uid,"
                           ":target_kind,:root,:job_id,:submitted_at,:dependency,282,'12:00:00')", record)

    def lookup(self):
        return lookup_submissions("aurora", "pbs", "study", [self.target])

    def test_missing_or_unreadable_database_does_not_change_files(self):
        self.assertEqual(self.lookup(), {})
        self.assertFalse(self.db.exists())
        self.db.write_bytes(b"unreadable database")
        self.assertEqual(self.lookup(), {})
        self.assertEqual(self.db.read_bytes(), b"unreadable database")

    def test_exact_target_and_alias_only(self):
        root = self.home / "run"
        root.mkdir()
        alias = self.home / "link"
        alias.symlink_to(root)
        job = "71001.pbs-01.cluster.example"
        self.save([
            {"job_id": job, "root": str(alias)},
            {"job_id": "1.host", "machine": "polaris"},
            {"job_id": "2.host", "scheduler": "slurm"},
            {"job_id": "3.host", "target_kind": "simulation"},
            {"job_id": "4.host", "target_uid": "pool_2"},
            {"job_id": "5.host", "project_uid": "other"},
            {"job_id": "6.host", "root": str(root / "other")},
            {"job_id": "7.host", "submitted_at": "2026-02-30T01:01:01Z"},
            {"job_id": "8"},
        ])
        original = self.db.read_bytes()
        self.assertEqual(self.lookup(), {"pool_1": [{
            "job_id": job, "submitted_at": "2026-12-22T06:14:41Z", "dependency": None,
            "nodes": 282, "walltime": "12:00:00",
        }]})
        self.assertEqual(self.db.read_bytes(), original)

    def test_newest_sixteen_slurm_submissions_per_simulation(self):
        target = {**self.target, "target_kind": "simulation", "target_uid": "sim_1"}
        self.save([{**target, "scheduler": "slurm", "job_id": str(100 - i),
                    "submitted_at": f"2026-12-22T06:14:{i:02}Z"} for i in range(20)])
        result = lookup_submissions("aurora", "slurm", "study", [self.target, target])
        self.assertEqual(set(result), {"sim_1"})
        self.assertEqual([row["job_id"] for row in result["sim_1"]], [str(i) for i in range(81, 97)])

    def test_current_job_then_next_in_dependency_chain(self):
        jobs = [{"job_id": "3.host", "dependency": "afterok:2.host"},
                {"job_id": "2.host", "dependency": "afterok:1.host"},
                {"job_id": "1.host", "dependency": None}]
        states = {row["job_id"]: "PENDING" for row in jobs}
        self.assertEqual(choose_submission(jobs, states), jobs[2])
        states["1.host"] = "RUNNING"
        self.assertEqual(choose_submission(jobs, states), jobs[2])
        states["1.host"] = "COMPLETED"
        self.assertEqual(choose_submission(jobs, states), jobs[1])
        self.assertEqual(choose_submission(jobs, {"3.host": "PENDING"}), jobs[0])

    def test_missing_ambiguous_or_cyclic_jobs(self):
        jobs = [{"job_id": "1"}, {"job_id": "2"}]
        self.assertIsNone(choose_submission(jobs, {}))
        for state in ("PENDING", "RUNNING"):
            self.assertIsNone(choose_submission(jobs, {"1": state, "2": state}))
        cycle = [{"job_id": "1", "dependency": "afterok:2"}, {"job_id": "2", "dependency": "afterok:1"}]
        self.assertIsNone(choose_submission(cycle + [{"job_id": "3"}], dict.fromkeys("123", "PENDING")))
