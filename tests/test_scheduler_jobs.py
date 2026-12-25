"""Run the streamed dashboard readers with fake schedulers and an isolated ledger."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dlite.menubar import folder_actions, scheduler_jobs
from dlite.tools.dlite_submit import SCHEMA


class SchedulerJobTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.ledger = Path(home.name) / "operations.sqlite"
        self.calls = []
        self.results = {}
        for context in (patch.dict(os.environ, DLITE_HOME=home.name),
                        patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name="alice")),
                        patch.object(folder_actions, "connection_options", return_value=()),
                        patch.object(subprocess, "run", side_effect=self.run_reader)):
            context.start()
            self.addCleanup(context.stop)

    def run_reader(self, command, **kwargs):
        tool = command[0]
        self.calls.append(tool)
        if tool == "/usr/bin/ssh":
            with redirect_stdout(StringIO()) as stream:
                exec(compile(kwargs["input"], "<scheduler-jobs>", "exec"), {})
            return SimpleNamespace(returncode=0, stdout=stream.getvalue())
        if tool in ("squeue", "sacct"):
            self.assertIn("--user=alice", command)
            self.assertEqual(kwargs["env"]["TZ"], "UTC")
        return SimpleNamespace(returncode=0, stdout=self.results[tool], stderr="")

    def pbs(self, **rows):
        jobs = {f"{key}.site": dict({"Job_Owner": "alice@login", "Job_Name": "scan", "ctime": 1767358800},
                                    **values) for key, values in rows.items()}
        self.results["qselect"] = "\n".join(jobs).encode()
        self.results["qstat"] = json.dumps({"Jobs": jobs}).encode()

    def test_pbs_history_shares_the_whole_queue_without_recovering_pending_folders(self):
        self.pbs(**{
            "1": dict(job_state="Q", estimated={"start_time": 4102444800}, queue="small",
                      comment="Not Running: Not enough free nodes available",
                      Resource_List=dict(nodect=10, walltime="03:00:00", other="private"),
                      Variable_List={"PBS_O_WORKDIR": "/lus/flare/projects/scan", "TOKEN": "private"}),
            "2": dict(job_state="H", depend="afterok:1.site@site"),
            "3": dict(job_state="H", Hold_Types="u"), "4": dict(job_state="W"),
            "5": dict(job_state="R", stime=1767358860, resources_used={"walltime": "00:02:45"}),
            "6": dict(job_state="R", Job_Owner="other@login"),
        })
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute(SCHEMA)
            db.execute("""INSERT INTO submissions(machine,scheduler,job_id,root,project_uid,target_uid,
                         target_kind,submitted_at) VALUES('aurora','pbs','1.site','/flare/scan','project',
                         'scan','pool','2026-01-02T13:00:00Z')""")
        before = self.ledger.read_bytes()
        history = folder_actions.discover_history("aurora")
        self.assertEqual([j["job_id"] for j in history["jobs"]], ["5.site"])
        self.assertEqual(self.calls, ["/usr/bin/ssh", "qselect", "qstat"])
        jobs = history["scheduler_jobs"]["jobs"]
        self.assertEqual([j["status"] for j in jobs], ["Pending", "Held", "Held", "Pending", "Running"])
        self.assertNotIn("private", json.dumps(jobs))
        self.assertEqual(jobs[0]["target_uid"], "scan")
        self.assertEqual(jobs[0]["estimated_start"], "2100-01-01T00:00:00Z")
        self.assertEqual(jobs[0]["reason"], "Not enough free nodes available")
        self.assertEqual((jobs[0]["nodes"], jobs[0]["walltime"], jobs[0]["queue"]), (10, "03:00:00", "small"))
        self.assertEqual(jobs[1]["dependency"], "afterok:1.site")
        self.assertEqual(jobs[1]["reason"], "Waiting for 1 to succeed")
        self.assertEqual(jobs[2]["reason"], "User hold")
        self.assertEqual(jobs[4]["elapsed"], "00:02:45")
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_finished_jobs_include_exit_evidence_and_cancellations_before_start(self):
        self.pbs(**{
            "1": dict(job_state="F", Exit_status=0, obittime=1767358900),
            "2": dict(job_state="F", Exit_status=1, history_timestamp=1767358900),
            "3": dict(job_state="F", substate=91, Exit_status=0, obittime=1767358900),
            "4": dict(job_state="F", Exit_status=-29, obittime=1767358900),
            "5": dict(job_state="X", obittime=1767358900),
        })
        inventory = scheduler_jobs.discover_jobs("polaris")
        self.assertTrue(inventory["complete"])
        rows = inventory["jobs"]
        self.assertEqual([r["status"] for r in rows], ["Completed", "Failed", "Terminated", "Terminated", "Unknown"])
        self.assertEqual(rows[1]["exit_code"], 1)
        self.assertEqual(rows[1]["ended_at"], "2026-01-02T13:01:40Z")
        self.assertFalse(self.ledger.exists())

    def test_slurm_queue_and_accounting_use_distinct_observations(self):
        self.results["squeue"] = "\n".join(
            f"{jid}|alice|{state}|2026-01-02T12:30:00|{start}|test|/work|cpu|2|1:00:00|0:11|{dep}|{reason}"
            for jid, state, start, dep, reason in [
                ("10", "FAILED", "2026-01-02T13:00:00", "(null)", "None"),
                ("11", "PENDING", "2100-01-01T00:00:00", "afterok:10", "Dependency"),
                ("12", "PENDING", "N/A", "(null)", "JobHeldUser"),
                ("13_1", "RUNNING", "2026-01-02T13:00:00", "(null)", "None"),
            ])
        self.results["sacct"] = "\n".join(
            f"{jid}|alice|perlmutter|s{jid}|{state}|2026-01-02T12:30:00|{start}|2026-01-02T13:20:00|"
            f"test|/work|{code}|cpu|2|1:00:00|0:30"
            for jid, state, start, code in [
                ("11", "CANCELLED", "Unknown", "0:0"), ("10", "FAILED", "2026-01-02T13:00:00", "1:0"),
                ("9", "CANCELLED by 12", "Unknown", "0:0"), ("10.batch", "FAILED", "Unknown", "1:0")])
        inventory = scheduler_jobs.discover_jobs("perlmutter")
        self.assertEqual(self.calls, ["/usr/bin/ssh", "sacct", "squeue"])
        self.assertTrue(inventory["complete"])
        by_id = {job["job_id"]: job for job in inventory["jobs"]}
        self.assertEqual(len(inventory["jobs"]), 5)
        self.assertEqual({key: value["status"] for key, value in by_id.items()},
                         {"9": "Terminated", "10": "Failed", "11": "Pending", "12": "Held", "13_1": "Running"})
        self.assertNotIn("started_at", by_id["11"])
        self.assertEqual(by_id["11"]["estimated_start"], "2100-01-01T00:00:00Z")
        self.assertEqual(by_id["11"]["dependency"], "afterok:10")
        self.assertEqual(by_id["10"]["exit_code"], 1)
        self.assertEqual(by_id["13_1"]["nodes"], 2)

    def test_partial_slurm_output_and_unsupported_destinations(self):
        for value in (["aurora"], "user@host", None):
            with self.assertRaises(ValueError):
                scheduler_jobs.discover_jobs(value)
        self.assertFalse(self.calls)
        self.results.update(squeue="broken", sacct="")
        self.assertFalse(scheduler_jobs.discover_jobs("perlmutter")["complete"])
