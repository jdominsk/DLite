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

from dlite.menubar.status_sync_folders import collect_folder_status
from dlite.menubar.status_sync_polaris import collect_status as collect_pbs_status
from dlite.menubar.status_sync_remote import collect_status


class RemoteStatusSyncTests(unittest.TestCase):
    def test_pbs_array_uses_only_the_exact_qualified_element_for_status(self):
        from dlite.menubar.status_sync_submissions import _SUBMISSION_JOB_IDS
        from dlite.tools.dlite_submit import job_number
        ids = ["42", "42[].server", "42[1].server", "42[2].server"]
        for job in ids:
            self.assertEqual(job_number("pbs", job), job)
        self.assertEqual([job for job in ids if _SUBMISSION_JOB_IDS["pbs"].fullmatch(job)], ids[2:])
        reply = {"Jobs": {"42[1].server": {"job_state": "R"}, "42[2].other": {"job_state": "R"},
                          "42[].server": {"job_state": "R"}, "42": {"job_state": "R"}}}
        with patch("dlite.menubar.status_sync_polaris.subprocess.run", return_value=SimpleNamespace(
                stdout=json.dumps(reply).encode(), returncode=0)) as qstat:
            result = collect_pbs_status(ids)
        self.assertEqual(qstat.call_args.args[0][-2:], ids[2:])
        self.assertEqual([item["job_id"] for item in result["observations"]], ["42[1].server"])
        self.assertEqual(result["skipped"], 3)

    def test_pbs_partial_history_requires_an_exact_id_and_terminal_evidence(self):
        server = "polaris-pbs-01.example"
        running, stopped, expired, ambiguous = [f"{number}.{server}" for number in (123, 456, 789, 321)]
        record = {"Jobs": {
            running: {"job_state": "R", "stime": "Fri Jan  2 12:00:00 2026"},
            stopped: {"job_state": "F", "history_timestamp": 1767358800, "Exit_status": -29},
            ambiguous: {"job_state": "F", "Exit_status": 0},
            "789.other.example": {"job_state": "R"},
        }}
        with patch("dlite.menubar.status_sync_polaris.subprocess.run", return_value=SimpleNamespace(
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
            with patch("dlite.menubar.status_sync_remote.active_job_states", return_value={"102_1": "RUNNING"}) as slurm:
                result = collect_status(plan)
            slurm.assert_called_once_with({"102_1", "103"})
            self.assertEqual(result["checked"], 6)
            self.assertEqual(result["pool_counts"], [5, 1])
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

    def test_pool_query_checks_all_requested_rows_in_the_same_snapshot(self):
        with TemporaryDirectory() as directory, patch(
            "dlite.menubar.status_sync_remote.active_job_states", return_value={"17": "RUNNING"}
        ) as slurm:
            pool = Path(directory) / "pool.db"
            with closing(sqlite3.connect(pool)) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("CREATE TABLE runs (case_id TEXT, run_dir TEXT, status TEXT, job_id TEXT)")
                conn.executemany("INSERT INTO runs VALUES (?,?,?,?)", [
                    ("sibling", "b", "RUNNING", "17"),
                    ("other", "c", "RUNNING", "18"),
                    ("selected", "a", "SUCCESS", None),
                ])
                conn.commit()
                cases = [{"case_id": "selected"}, {"case_id": "sibling"}]
                request = {"path": str(pool), "cases": cases, "required_count": 1}
                result = collect_status([request])
                self.assertEqual([r["case_id"] for r in result["observations"]], ["selected", "sibling"])
                self.assertEqual((result["checked"], result["skipped"]), (2, 0))
                slurm.assert_called_once_with({"17"})

                mismatch = {"case_id": "selected", "run_dir": str(pool.parent / "wrong")}
                missing = collect_status([{**request, "cases": [mismatch, cases[1]]}])
                self.assertEqual([r["case_id"] for r in missing["observations"]], ["sibling"])
                self.assertEqual((missing["checked"], missing["skipped"]), (2, 1))

    def test_missing_or_unreadable_pool_rows_count_towards_the_whole_request(self):
        with TemporaryDirectory() as directory:
            pool = Path(directory) / "pool.db"
            with closing(sqlite3.connect(pool)) as conn, conn:
                conn.execute("CREATE TABLE cases (case_id TEXT, out_dir TEXT, status TEXT)")
                conn.executemany("INSERT INTO cases VALUES (?, ?, 'SUCCESS')", [(v, v) for v in ("a", "b", "c")])
            cases = [{"case_id": v} for v in ("a", "b", "c")]
            request = {"path": str(pool), "cases": cases, "required_count": 2}
            missing = collect_status([{**request, "cases": [{"case_id": "missing"}, *cases[1:]]}])
            self.assertEqual([r["case_id"] for r in missing["observations"]], ["b", "c"])
            self.assertEqual((missing["checked"], missing["skipped"]), (3, 1))
            combined = collect_status([request, {**request, "path": str(pool.parent / "missing.db")}])
            self.assertEqual(combined["pool_counts"], [3, 3])
            self.assertEqual((combined["checked"], combined["skipped"], combined["unreadable_pools"]),
                             (6, 3, 1))

    def test_pbs_pool_requires_unique_exact_running_job_and_matching_claim(self):
        with TemporaryDirectory() as directory:
            pool = Path(directory) / "pool.db"
            rows = [
                ("live", "RUNNING", "11.server", None),
                ("shared", "RUNNING", None, "11.server"),
                ("expired", "RUNNING", "12.server", None),
                ("duplicate", "RUNNING", "13.server", None),
                ("conflict", "RUNNING", "11.server", "14.server"),
                ("short", "RUNNING", None, "11"),
                ("queued", "RUNNING", None, "15.server"),
                ("done", "SUCCESS", "16.server", None),
            ]
            with closing(sqlite3.connect(pool)) as conn, conn:
                conn.execute("CREATE TABLE runs (case_id TEXT, run_dir TEXT, status TEXT, pbs_job_id TEXT, job_id TEXT)")
                conn.executemany("INSERT INTO runs VALUES (?,?,?,?,?)", [(r[0], *r) for r in rows])
            response = b'{"Jobs":{"11.server":{"job_state":"R"},"12.other":{"job_state":"R"},' \
                       b'"13.server":{"job_state":"R"},"13.server":{"job_state":"R"},"15.server":{"job_state":"Q"}}}'
            request = {"path": str(pool), "cases": [{"case_id": row[0]} for row in rows]}
            with patch("dlite.menubar.status_sync_polaris.subprocess.run",
                       return_value=SimpleNamespace(stdout=response, returncode=1)) as qstat:
                result = collect_status([request], pbs_reader=collect_pbs_status)
            qstat.assert_called_once()
            self.assertEqual(qstat.call_args.args[0][0], "qstat")
            self.assertEqual(qstat.call_args.args[0][-4:], ["11.server", "12.server", "13.server", "15.server"])
            self.assertEqual([(r["case_id"], r["job_state"]) for r in result["observations"]],
                             [("live", "RUNNING"), ("shared", "RUNNING"), ("done", None)])
            self.assertEqual([r["case_id"] for r in result["reported_active"]],
                             ["expired", "duplicate", "conflict", "short", "queued"])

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
            with patch("dlite.menubar.status_sync_folders._read_queue", return_value={}):
                result = collect_folder_status([case], recover=True)
                self.assertEqual("SUCCESS", result["observations"][0]["status"])
                restarted = root / "restart.log"
                restarted.write_text("Starting from checkpoint", encoding="utf-8")
                newer = completed.stat().st_mtime_ns + 1_000_000_000
                os.utime(restarted, ns=(newer, newer))
                case["logs"].append(str(restarted))
                self.assertEqual(1, collect_folder_status([case], recover=True)["skipped"])

    def test_folder_check_requires_the_exact_slurm_job_identity(self):
        with TemporaryDirectory() as directory:
            case = {"run_dir": directory, "job_id": "42"}
            queue = {directory: [("43", "RUNNING", None, None)]}
            with patch("dlite.menubar.status_sync_folders._read_queue", return_value=queue):
                self.assertEqual(1, collect_folder_status([case])["skipped"])
                queue[directory] = [("42", "PENDING", "2026-01-02T12:00:00", None)]
                result = collect_folder_status([case])
                self.assertEqual("PENDING", result["observations"][0]["status"])

    def test_selected_folders_query_only_recorded_jobs_and_keep_exact_work_directories(self):
        with TemporaryDirectory() as directory:
            paths = [Path(directory) / name for name in ("a", "b", "c")]
            for path in paths:
                path.mkdir()
            cases = [{"run_dir": str(path), "job_id": job_id}
                     for path, job_id in zip(paths, ("42", "43_1", "--all"))]
            output = (f"42|RUNNING|||{paths[0]}\n43_1|RUNNING|||{paths[2]}\n"
                      f"99|RUNNING|||{paths[1]}\n")
            with patch("dlite.menubar.status_sync_folders.subprocess.run",
                       return_value=SimpleNamespace(stdout=output, returncode=0)) as scheduler:
                result = collect_folder_status(cases, scoped=True)
            scheduler.assert_called_once()
            self.assertEqual(scheduler.call_args.args[0][0], "squeue")
            self.assertIn("--jobs=42,43_1", scheduler.call_args.args[0])
            self.assertEqual([item["job_id"] for item in result["observations"]], ["42"])
            self.assertEqual(result["skipped"], 2)

    def test_registered_logs_require_explicit_recovery_even_without_a_job_id(self):
        with TemporaryDirectory() as directory:
            log = Path(directory) / "run.log"
            log.write_text("AGIK: failed\n", encoding="utf-8")
            case = {"run_dir": directory, "kind": "AGIK", "logs": [str(log)]}
            with patch("dlite.menubar.status_sync_folders.subprocess.run") as scheduler:
                with patch("pathlib.Path.resolve", side_effect=AssertionError("opened a simulation folder")), \
                        patch("os.open", side_effect=AssertionError("opened a log")):
                    self.assertEqual(collect_folder_status([case], scoped=True)["skipped"], 1)
                result = collect_folder_status([case], scoped=True, recover=True)
            scheduler.assert_not_called()
            self.assertEqual(result["observations"][0]["status"], "CRASHED")

    def test_selected_folder_accounting_matches_the_recorded_job_and_log_pair(self):
        with TemporaryDirectory() as directory:
            stdout, stderr = (Path(directory) / name for name in ("run.out", "run.err"))
            stamp = datetime(2026, 1, 2, 12, 1, tzinfo=timezone.utc).timestamp()
            for path in (stdout, stderr):
                path.write_text("attempt\n", encoding="utf-8")
                os.utime(path, (stamp, stamp))
            case = {"run_dir": directory, "logs": [str(stdout), str(stderr)],
                    "stdout_log": str(stdout), "stderr_log": str(stderr),
                    "started_at": "2026-01-02T12:00:00+00:00"}
            output = f"42.7|TIMEOUT|2026-01-02T12:00:01|2026-01-02T12:02:00|{stdout}|{stderr}\n"
            with patch("dlite.menubar.status_sync_folders.subprocess.run",
                       return_value=SimpleNamespace(stdout=output, returncode=0)) as scheduler:
                self.assertEqual(collect_folder_status([case], scoped=True, recover=True)["skipped"], 1)
                scheduler.assert_not_called()
                other = collect_folder_status([{**case, "job_id": "42.8"}], scoped=True, recover=True)
                self.assertEqual(other["skipped"], 1)
                result = collect_folder_status([{**case, "job_id": "42.7"}], scoped=True, recover=True)
                self.assertEqual(result["observations"][0]["status"], "INTERRUPTED")
            self.assertEqual([call.args[0][0] for call in scheduler.call_args_list], ["sacct", "sacct"])
            self.assertIn("--jobs=42.8", scheduler.call_args_list[0].args[0])
            self.assertIn("--jobs=42.7", scheduler.call_args_list[1].args[0])

    def test_folder_check_recognizes_timestamped_slurm_timeout_before_cleanup(self):
        with TemporaryDirectory() as directory:
            log = Path(directory) / "run.log"
            marker = ("[2026-01-02T23:20:41.921] error: *** STEP 12345.10 ON node1 "
                      "CANCELLED AT 2026-01-02T23:20:41 DUE TO TIME LIMIT ***\n")
            cleanup = ("srun: Job step aborted: Waiting up to 32 seconds for job step to finish.\n"
                       "srun: error: node1: task 0: Terminated\n")
            case = {"run_dir": directory, "kind": "AGIK", "logs": [str(log)]}
            with patch("dlite.menubar.status_sync_folders._read_queue", return_value={}):
                log.write_text(marker + cleanup + "srun: Terminating StepId=12345.10\n", encoding="utf-8")
                self.assertEqual("INTERRUPTED", collect_folder_status([case], recover=True)["observations"][0]["status"])
                log.write_text(marker + cleanup + "srun: Terminating StepId=12345.11\n", encoding="utf-8")
                self.assertEqual(1, collect_folder_status([case], recover=True)["skipped"])
                log.write_text(marker + cleanup + "Starting from checkpoint\n", encoding="utf-8")
                self.assertEqual(1, collect_folder_status([case], recover=True)["skipped"])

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
            with patch("dlite.menubar.status_sync_folders._read_step_accounting",
                       return_value=accounting) as sacct:
                result = collect_folder_status(cases, recover=True)
            sacct.assert_called_once_with({"111.2", "123.2"})
            self.assertEqual(1, result["skipped"])
            self.assertEqual([("case_a", "INTERRUPTED", "123.2")],
                             [(row["case_id"], row["status"], row["job_id"]) for row in result["observations"]])

            accounting["111.2"] = [("RUNNING", datetime(2026, 1, 2, 12, 2, tzinfo=timezone.utc), None)]
            with patch("dlite.menubar.status_sync_folders._read_step_accounting", return_value=accounting):
                self.assertEqual(2, collect_folder_status(cases, recover=True)["skipped"])
