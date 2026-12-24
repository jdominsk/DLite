import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dlite.core.pool_runtime import (
    claim_next_run,
    classify_process_result,
    dispatch_handoffs,
    finish_run,
    initialize_workers,
    request_handoff,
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


class PoolHandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.runtime = self.root / ".pbs-test"
        self.runtime.mkdir()
        self.db = sqlite3.connect(self.root / "pool.db")
        self.client = sqlite3.connect(self.root / "pool.db")
        self.addCleanup(self.db.close)
        self.addCleanup(self.client.close)
        self.db.executescript(SCHEMA)
        initialize_workers(self.db)
        self.checkpoint = self.root / "checkpoint"
        self.checkpoint.write_bytes(b"saved")
        self.active = {}
        self.add(1)
        self.claim(1, "first")

    def add(self, run_id, status="PENDING"):
        with self.db:
            self.db.execute("INSERT INTO runs(id,case_id,status) VALUES (?,?,?)",
                            (run_id, f"case-{run_id}", status))

    def claim(self, worker, token, job="123.pbs"):
        path = self.runtime / f"stop-{worker}-{token}"
        row = claim_next_run(self.db, worker_id=worker, job_id=job,
                             stop_path=path, deadline=time.time() + 3600)
        if row is not None:
            self.active[worker] = path
        return row

    def request(self, worker=1, case="case-1", job="123.pbs"):
        return request_handoff(self.client, worker, case, root=self.root, expected_job=job)

    def dispatch(self):
        return dispatch_handoffs(self.db, job_id="123.pbs", active=self.active)

    def finish(self, **changes):
        args = dict(run_id=1, worker_id=1, exit_code=0, stopped=True,
                    checkpoint=str(self.checkpoint), stop_path=self.active[1])
        return finish_run(self.db, **{**args, **changes})

    def test_reservation_is_exclusive_and_old_case_waits_for_next_allocation(self):
        self.add(2)
        self.add(3)
        self.request()
        self.assertFalse(self.active[1].exists())
        self.assertEqual(self.claim(2, "other")["id"], 3)
        with self.assertRaises(ValueError):
            self.request(2, "case-3")
        self.assertEqual(self.dispatch(), [1])
        self.assertTrue(self.active[1].is_file())
        self.assertFalse(self.active[2].exists())
        self.assertEqual(self.dispatch(), [])
        self.assertEqual(self.finish().status, "INTERRUPTED")
        self.assertIsNone(self.claim(3, "idle"))
        self.assertEqual(self.claim(1, "new")["id"], 2)
        self.assertFalse(self.active[1].exists())
        self.finish(run_id=2, stopped=False)
        self.finish(run_id=3, worker_id=2, stop_path=self.active[2], stopped=False)
        self.assertIsNone(self.claim(1, "idle"))
        initialize_workers(self.db)
        old = self.claim(1, "restart", job="124.pbs")
        self.assertEqual((old["id"], old["restart_path"]), (1, str(self.checkpoint)))

    def test_manual_switch_prefers_fresh_work_over_an_earlier_restart(self):
        self.add(2, "INTERRUPTED")
        self.add(3)
        self.request()
        self.dispatch()
        self.finish()
        self.assertEqual(self.claim(1, "fresh")["id"], 3)

    def test_reject_empty_queue_stale_targets_duplicate_and_wrong_attempt(self):
        with self.assertRaises(ValueError):
            self.request()
        self.add(2)
        with self.assertRaises(ValueError):
            initialize_workers(self.client)
        with self.assertRaises(ValueError):
            self.request(case="case-2")
        with self.assertRaises(ValueError):
            self.request(job="999.pbs")
        self.assertEqual(self.dispatch(), [])
        self.request()
        with self.assertRaises(ValueError):
            self.request()
        stale = self.runtime / "stale"
        self.assertEqual(dispatch_handoffs(self.db, job_id="123.pbs", active={1: stale}), [])
        self.assertFalse(stale.exists() or self.active[1].exists())
        self.assertEqual(self.dispatch(), [1])
        with self.assertRaises(ValueError):
            self.finish(stop_path=stale)
        self.assertEqual(self.finish().status, "INTERRUPTED")

    def test_walltime_preempts_the_reserved_switch_and_bars_new_claims(self):
        self.add(2)
        self.request()
        (self.runtime / "STOP_CLAIMING").touch()
        self.assertEqual(self.dispatch(), [])
        self.active[1].touch()
        self.assertEqual(self.finish(walltime_stop_requested=True).status, "INTERRUPTED")
        self.assertIsNone(self.claim(1, "reserved"))
        self.assertIsNone(self.claim(2, "ordinary"))

    def test_missing_checkpoint_is_a_failure_and_releases_the_reservation(self):
        self.add(2)
        self.request()
        self.dispatch()
        self.assertEqual(self.finish(checkpoint=None).status, "CRASHED")
        self.assertEqual(self.claim(2, "released")["id"], 2)

    def test_nonzero_exit_is_not_a_clean_handoff(self):
        self.add(2)
        self.request()
        self.dispatch()
        self.assertEqual(self.finish(exit_code=6).status, "CRASHED")

    def test_cli_uses_existing_pool_and_only_queues_the_request(self):
        from dlite.cli import build_parser
        self.add(2)
        parser = build_parser()
        args = parser.parse_args(["pool-handoff", str(self.root / "pool.db"), "1",
                                  "--case", "case-1", "--job-id", "123.pbs"])
        out = io.StringIO()
        with redirect_stdout(out):
            args.func(args)
        result = json.loads(out.getvalue())
        self.assertEqual(result["state"], "requested")
        self.assertIn("case-1 -> case-2", result["message"])
        self.assertFalse(self.active[1].exists())
        self.assertEqual(self.dispatch(), [1])
        args.pool_db = self.root / "missing.db"
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            args.func(args)
        self.assertFalse(args.pool_db.exists())

    def test_rollback_never_signals_and_expiry_blocks_new_work(self):
        self.add(2)
        self.db.executescript("""
            CREATE TRIGGER cancel_request BEFORE INSERT ON events
            WHEN NEW.event='HANDOFF_REQUEST'
            BEGIN SELECT RAISE(ABORT,'invalid request'); END;
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.request()
        self.assertIsNone(self.db.execute("SELECT next_id FROM worker_control").fetchone()[0])
        self.assertEqual(self.dispatch(), [])
        self.assertFalse(self.active[1].exists())
        with patch("dlite.core.pool_runtime.time.time", return_value=time.time()+7200):
            with self.assertRaises(ValueError):
                self.request()
            self.assertIsNone(claim_next_run(self.db, worker_id=2, job_id="123.pbs",
                                            stop_path=self.runtime / "late", deadline=time.time()-1))


if __name__ == "__main__":
    unittest.main()
