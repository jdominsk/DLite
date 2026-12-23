import os
import sqlite3
import unittest
from unittest.mock import patch

from dlite.core.pool_runtime import (
    claim_next_run,
    classify_process_result,
    finish_run,
    recover_stale_running,
)


SCHEMA = """
CREATE TABLE runs (
  id INTEGER PRIMARY KEY,
  case_id TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL,
  worker_id INTEGER,
  claimed_at TEXT,
  started_at TEXT,
  finished_at TEXT,
  exit_code INTEGER,
  stdout_log TEXT,
  stderr_log TEXT,
  last_error TEXT
);
CREATE TABLE events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER,
  event TEXT NOT NULL,
  status TEXT,
  worker_id INTEGER,
  message TEXT,
  created_at TEXT NOT NULL
);
"""


class PoolRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(SCHEMA)

    def tearDown(self):
        self.conn.close()

    def test_success_is_not_overridden_by_log_content(self):
        result = classify_process_result(0, walltime_stop_requested=False)
        self.assertEqual(result.status, "SUCCESS")

    def test_walltime_stop_has_priority_over_nonzero_exit(self):
        result = classify_process_result(6, walltime_stop_requested=True)
        self.assertEqual(result.status, "INTERRUPTED")

    def test_interrupted_rows_are_claimable_before_later_pending_rows(self):
        self.conn.execute(
            "INSERT INTO runs(id,case_id,status) VALUES (1,'restart','INTERRUPTED')"
        )
        self.conn.execute(
            "INSERT INTO runs(id,case_id,status) VALUES (2,'fresh','PENDING')"
        )
        self.conn.commit()
        row = claim_next_run(
            self.conn, worker_id=3, timestamp="2026-07-28T00:00:00Z"
        )
        self.assertEqual(row["case_id"], "restart")
        status = self.conn.execute(
            "SELECT status FROM runs WHERE id=1"
        ).fetchone()[0]
        self.assertEqual(status, "RUNNING")

    def test_claim_replaces_old_job_ids_and_preserves_event(self):
        for column in ("pbs_job_id", "slurm_job_id", "job_id"):
            self.conn.execute(f"ALTER TABLE runs ADD COLUMN {column} TEXT DEFAULT 'stale'")
        pbs = "901.pbs-01.cluster.example"
        slurm = "123_4"
        unknown = (None, None, None)
        for index, (env, expected) in enumerate([
            ({"PBS_JOBID": pbs}, (pbs, None, pbs)),
            ({"SLURM_JOB_ID": slurm}, (None, slurm, slurm)),
            ({"PBS_JOBID": pbs, "SLURM_JOB_ID": slurm}, unknown),
            ({"PBS_JOBID": "invalid"}, unknown),
            ({"SLURM_JOB_ID": "123.batch"}, unknown),
            ({}, unknown),
        ]):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                self.conn.execute("INSERT INTO runs(case_id,status) VALUES (?, 'INTERRUPTED')",
                                  (str(index),))
                self.conn.commit()
                row = claim_next_run(self.conn, worker_id=7)
                values = self.conn.execute(
                    "SELECT pbs_job_id,slurm_job_id,job_id FROM runs WHERE id=?", (row["id"],)
                ).fetchone()
                self.assertEqual(tuple(values), expected)
                event = self.conn.execute(
                    "SELECT event,status,worker_id,message FROM events WHERE run_id=?", (row["id"],)
                ).fetchone()
                self.assertEqual(tuple(event), ("CLAIM", "RUNNING", 7, "Atomic worker claim"))

    def test_generic_job_column_is_part_of_the_claim_transaction(self):
        self.conn.executescript("""
            ALTER TABLE runs ADD COLUMN job_id TEXT;
            INSERT INTO runs(case_id,status,job_id) VALUES ('retry','INTERRUPTED','old');
            CREATE TRIGGER verify_claim BEFORE INSERT ON events BEGIN
                SELECT CASE WHEN (SELECT job_id FROM runs WHERE id=NEW.run_id) IS '321.pbs'
                    THEN RAISE(ABORT,'job already updated') END;
            END;
        """)
        with patch.dict(os.environ, {"PBS_JOBID": "321.pbs"}, clear=True):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "job already updated"):
                claim_next_run(self.conn, worker_id=1)
        self.conn.rollback()
        row = self.conn.execute("SELECT status,job_id FROM runs").fetchone()
        self.assertEqual(tuple(row), ("INTERRUPTED", "old"))

    def test_finish_uses_exit_code_not_traceback_text(self):
        self.conn.execute(
            "INSERT INTO runs(id,case_id,status) VALUES (1,'case','RUNNING')"
        )
        self.conn.commit()
        result = finish_run(
            self.conn,
            run_id=1,
            worker_id=0,
            exit_code=0,
            walltime_stop_requested=False,
            stderr_log="contains-a-Traceback.err",
            timestamp="2026-07-28T00:10:00Z",
        )
        self.assertEqual(result.status, "SUCCESS")
        row = self.conn.execute(
            "SELECT status,exit_code,last_error FROM runs WHERE id=1"
        ).fetchone()
        self.assertEqual(row, ("SUCCESS", 0, None))

    def test_recover_running_preserves_files_by_only_updating_sql(self):
        self.conn.execute(
            "INSERT INTO runs(id,case_id,status) VALUES (1,'case','RUNNING')"
        )
        self.conn.commit()
        count = recover_stale_running(
            self.conn, timestamp="2026-07-28T00:20:00Z"
        )
        self.assertEqual(count, 1)
        status = self.conn.execute(
            "SELECT status FROM runs WHERE id=1"
        ).fetchone()[0]
        self.assertEqual(status, "INTERRUPTED")


if __name__ == "__main__":
    unittest.main()
