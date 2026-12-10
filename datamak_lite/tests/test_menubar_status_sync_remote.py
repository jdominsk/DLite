import os
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from datamak_lite.menubar.status_sync_folders import collect_folder_status
from datamak_lite.menubar.status_sync_polaris import collect_status as collect_pbs_status
from datamak_lite.menubar.status_sync_remote import collect_status


class RemoteStatusSyncTests(unittest.TestCase):
    def test_pbs_partial_history_requires_an_exact_id_and_terminal_evidence(self):
        server = "polaris-pbs-01.example"
        running, stopped, expired, ambiguous = [f"{number}.{server}" for number in (123, 456, 789, 321)]
        record = {"Jobs": {
            running: {"job_state": "R", "stime": "Fri Jan  2 12:00:00 2026"},
            stopped: {"job_state": "F", "history_timestamp": 1767358800, "Exit_status": -29},
            ambiguous: {"job_state": "F", "Exit_status": 0},
            "789.other.example": {"job_state": "R"},
        }}
        with patch("datamak_lite.menubar.status_sync_polaris.subprocess.run", return_value=SimpleNamespace(
            stdout=json.dumps(record).encode("utf-8"), returncode=153,
        )) as qstat:
            result = collect_pbs_status([running, stopped, expired, ambiguous])
        self.assertEqual((4, 2), (result["checked"], result["skipped"]))
        self.assertEqual({running: "RUNNING", stopped: "INTERRUPTED"},
                         {row["job_id"]: row["status"] for row in result["observations"]})
        self.assertEqual({running, stopped, expired, ambiguous}, set(qstat.call_args.args[0][-4:]))

    def test_only_exact_worker_cases_and_confirmed_running_claims(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            pool = root / "pool.sqlite"
            with closing(sqlite3.connect(pool)) as conn, conn:
                conn.execute(
                    "CREATE TABLE cases (case_id TEXT, out_dir TEXT, status TEXT, "
                    "slurm_job_id TEXT, claimed_at TEXT, finished_at TEXT)"
                )
                conn.executemany("INSERT INTO cases VALUES (?, ?, ?, ?, ?, ?)", [
                    ("done", "./done", "SUCCESS", "101", None, "2026-01-02T12:00:00+00:00"),
                    ("active", str(root / "active"), "RUNNING", "102_1", "2026-01-02T12:00:00+00:00", None),
                    ("stale", "stale", "RUNNING", "103", None, None),
                    ("duplicate-1", "duplicate", "PENDING", None, None, None),
                    ("duplicate-2", "./duplicate", "PENDING", None, None, None),
                ])
            missing_pool = root / "missing.sqlite"
            plan = [{"path": str(pool), "cases": [
                {"case_id": "done", "run_dir": str(root / "done")},
                {"case_id": "active"},
                {"case_id": "stale"},
                {"case_id": "done", "run_dir": str(root / "active")},
                {"run_dir": str(root / "duplicate")},
            ]}, {"path": str(missing_pool), "cases": [{"case_id": "missing"}]}]
            original = pool.read_bytes()
            with patch("datamak_lite.menubar.status_sync_remote.active_job_states", return_value={"102_1": "RUNNING"}) as slurm:
                result = collect_status(plan)
            slurm.assert_called_once_with({"102_1", "103"})
            self.assertEqual(result["checked"], 6)
            self.assertEqual(result["skipped"], 4)
            self.assertEqual(result["unreadable_pools"], 1)
            self.assertEqual(
                [(row["case_id"], row["status"], row["job_state"]) for row in result["observations"]],
                [("done", "SUCCESS", None), ("active", "RUNNING", "RUNNING")],
            )
            self.assertEqual(result["observations"][0]["run_dir"], str(root / "done"))
            self.assertEqual(result["observations"][0]["status_at"], "2026-01-02T12:00:00+00:00")
            self.assertEqual(pool.read_bytes(), original)
            self.assertFalse(missing_pool.exists())

    def test_folder_check_ignores_a_completion_when_another_log_shows_a_new_attempt(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            completed = root / "run.log"
            completed.write_text(
                "completed step: 42\nfinal time: 1.2\n"
                "Coarse timings [wall seconds; phase times measured on host]:\n"
                + "phase: 1\n" * 5
                + "run with diagnostics and I/O: 5\ntotal (completed work): 6\n",
                encoding="utf-8",
            )
            case = {"run_dir": directory, "kind": "AGIK", "logs": [str(completed)]}
            with patch("datamak_lite.menubar.status_sync_folders._read_queue", return_value={}):
                result = collect_folder_status([case])
                self.assertEqual("SUCCESS", result["observations"][0]["status"])
                restarted = root / "restart.log"
                restarted.write_text("Starting from checkpoint", encoding="utf-8")
                newer = completed.stat().st_mtime_ns + 1_000_000_000
                os.utime(restarted, ns=(newer, newer))
                case["logs"].append(str(restarted))
                self.assertEqual(1, collect_folder_status([case])["skipped"])

    def test_folder_check_requires_the_exact_slurm_job_identity(self):
        with TemporaryDirectory() as directory:
            case = {"run_dir": directory, "job_id": "42"}
            queue = {directory: [("43", "RUNNING", None, None)]}
            with patch("datamak_lite.menubar.status_sync_folders._read_queue", return_value=queue):
                self.assertEqual(1, collect_folder_status([case])["skipped"])
                queue[directory] = [("42", "PENDING", "2026-01-02T12:00:00", None)]
                result = collect_folder_status([case])
                self.assertEqual("PENDING", result["observations"][0]["status"])

    def test_folder_check_recognizes_timestamped_slurm_timeout_before_cleanup(self):
        with TemporaryDirectory() as directory:
            log = Path(directory) / "run.log"
            marker = ("[2026-01-02T23:20:41.921] error: *** STEP 12345.10 ON node1 "
                      "CANCELLED AT 2026-01-02T23:20:41 DUE TO TIME LIMIT ***\n")
            cleanup = ("srun: Job step aborted: Waiting up to 32 seconds for job step to finish.\n"
                       "srun: error: node1: task 0: Terminated\n")
            case = {"run_dir": directory, "kind": "AGIK", "logs": [str(log)]}
            with patch("datamak_lite.menubar.status_sync_folders._read_queue", return_value={}):
                log.write_text(marker + cleanup + "srun: Terminating StepId=12345.10\n", encoding="utf-8")
                self.assertEqual("INTERRUPTED", collect_folder_status([case])["observations"][0]["status"])
                log.write_text(marker + cleanup + "srun: Terminating StepId=12345.11\n", encoding="utf-8")
                self.assertEqual(1, collect_folder_status([case])["skipped"])
                log.write_text(marker + cleanup + "Starting from checkpoint\n", encoding="utf-8")
                self.assertEqual(1, collect_folder_status([case])["skipped"])

    def test_shared_pool_uses_cancelled_step_from_the_latest_worker_attempt(self):
        with TemporaryDirectory() as directory:
            logs = Path(directory) / "pool_logs"
            logs.mkdir()
            cases = []
            for case_id, header, number in (("case_a", "case_a", 2), ("case_b", "other_case", 3)):
                worker = logs / f"{case_id}.worker.log"
                worker.write_text(f"[2026-01-02T12:00:00Z] worker=1 starting case={header}\nrun_dir=.\n",
                                  encoding="utf-8")
                stderr = logs / f"{case_id}.stderr"
                stderr.write_text(f"srun: StepId=111.{number} tasks 0-3: running\n"
                                  f"srun: StepId=123.{number} tasks 0-3: running\n", encoding="utf-8")
                cases.append({"run_dir": directory, "case_id": case_id, "logs": [str(worker), str(stderr)]})
            accounting = {
                "111.2": [("CANCELLED", datetime(2026, 1, 2, 10, 1, tzinfo=timezone.utc),
                           datetime(2026, 1, 2, 10, 10, tzinfo=timezone.utc))],
                "123.2": [("CANCELLED", datetime(2026, 1, 2, 12, 1, tzinfo=timezone.utc),
                           datetime(2026, 1, 2, 12, 10, tzinfo=timezone.utc))],
            }
            with patch("datamak_lite.menubar.status_sync_folders._read_step_accounting",
                       return_value=accounting) as sacct:
                result = collect_folder_status(cases)
            sacct.assert_called_once_with({"111.2", "123.2"})
            self.assertEqual(1, result["skipped"])
            self.assertEqual([("case_a", "INTERRUPTED", "123.2")],
                             [(row["case_id"], row["status"], row["job_id"]) for row in result["observations"]])

            accounting["111.2"] = [("RUNNING", datetime(2026, 1, 2, 12, 2, tzinfo=timezone.utc), None)]
            with patch("datamak_lite.menubar.status_sync_folders._read_step_accounting", return_value=accounting):
                self.assertEqual(2, collect_folder_status(cases)["skipped"])
