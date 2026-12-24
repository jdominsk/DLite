"""P2 exercises the actual streamed login readers without a scheduler or worker filesystem."""
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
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

from dlite.core.hpc_history import history_cursor, history_store
from dlite.menubar import folder_actions, status_sync_history
from dlite.tools.dlite_submit import SCHEMA


def slurm(jid="10", state="COMPLETED", *, user="alice", cluster="perlmutter", sluid="s102",
          start="2026-01-02T12:00:00", end="2026-01-02T12:30:00", path="/pscratch/run"):
    return f"{jid}|{user}|{cluster}|{sluid}|{state}|2026-01-02T11:59:00|{start}|{end}|run|{path}"


class SchedulerHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Path(temp.name)
        self.ledger = self.config / "operations.sqlite"
        self.rows, self.calls = [], []
        self.code, self.warning = 0, ""
        for change in (patch.dict(os.environ, DLITE_HOME=temp.name, HOME="/home/alice"),
                       patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name="alice")),
                       patch.object(folder_actions, "connection_options", return_value=()),
                       patch.object(subprocess, "run", side_effect=self.command)):
            change.start()
            self.addCleanup(change.stop)

    def command(self, args, **opts):
        self.calls.append(args)
        if args[0] == "/usr/bin/ssh":
            self.assertNotIn("def inspect_folder(", opts["input"])
            with redirect_stdout(StringIO()) as output:
                exec(compile(opts["input"], "<history-check>", "exec"), {})
            return SimpleNamespace(returncode=0, stdout=output.getvalue())
        if args[0] == "qselect":
            self.assertEqual(args[1:], ["-x", "-u", "alice"])
            self.assertGreater(opts["timeout"], 9)
            return SimpleNamespace(stdout=b"42.aurora", stderr=b"", returncode=0)
        if args[0] == "qstat":
            job = {"Job_Owner": "alice@login", "job_state": "F", "ctime": 1767355140,
                   "stime": 1767355200, "obittime": 1767357000, "Variable_List": {"PBS_O_WORKDIR": "/flare/run"}}
            return SimpleNamespace(stdout=json.dumps({"Jobs": {"42.aurora": job}}).encode(), returncode=0)
        self.assertEqual(args[0], "sacct")
        for option in ("--local", "--allocations", "--user=alice", "--duplicates", "--array"):
            self.assertIn(option, args)
        self.assertEqual(opts["env"]["TZ"], "UTC")
        self.assertLessEqual(opts["timeout"], 12)
        return SimpleNamespace(stdout="\n".join(self.rows), stderr=self.warning, returncode=self.code)

    def check_history(self, machine):
        return folder_actions.run_folder_action("folder-discover", self.config, dict(machine=machine))

    def test_slurm_starts_only_array_and_requeues_replay_without_duplicate_rows(self):
        self.rows = [slurm(), slurm(), slurm("11_3", "CANCELLED by 12"), slurm("11.batch"),
                     slurm("12", "PENDING"), slurm("13", "CANCELLED", start="Unknown"),
                     slurm("10", "RUNNING", sluid="s103", start="2026-01-02T14:00:00", end="Unknown")]
        for _ in range(2):
            result = self.check_history("perlmutter")
            self.assertEqual([r["job_id"] for r in result["jobs"]], ["10", "10", "11_3"])
            self.assertEqual(len({r["id"] for r in result["jobs"]}), 3)
            self.assertIsNotNone(history_cursor(self.config, "perlmutter"))
        self.assertEqual([args[0] for args in self.calls], ["/usr/bin/ssh", "sacct"] * 2)
        self.assertEqual(self.calls[0][-2], "perlmutter.nersc.gov")
        self.assertFalse(self.ledger.exists())
        with history_store(self.config) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM job_states").fetchone()[0], 3)
        folder_actions.run_folder_action("folder-list", self.config, {})
        self.assertEqual(len(self.calls), 4)

    def test_owner_watermark_has_overlap_and_full_window_after_account_change(self):
        now = datetime(2026, 1, 18, tzinfo=timezone.utc)
        cursor = dict(owner="alice", complete_at="2026-01-17T16:00:00Z")
        start = status_sync_history._history_start
        self.assertEqual(start("alice", cursor, now), "2026-01-17T10:00:00")
        for other in (None, dict(cursor, owner="bob"), dict(cursor, complete_at="2025-01-01T00:00:00Z"),
                      dict(cursor, complete_at="2026-01-19T00:00:00Z")):
            self.assertEqual(start("alice", other, now), "2026-01-04T00:00:00")

    def test_partial_history_keeps_valid_rows_without_advancing_watermark(self):
        self.rows = [slurm("2")]
        self.check_history("perlmutter")
        cursor = history_cursor(self.config, "perlmutter")
        self.code = 1
        self.rows = [slurm("3"), slurm(user="foreign"), slurm(cluster="other"), slurm("5", end="2025-01-01T10:00:00"),
                     slurm("6"), slurm("6", path="/conflict"), "broken"]
        result = self.check_history("perlmutter")
        self.assertEqual({r["job_id"] for r in result["jobs"]}, {"2", "3"})
        self.assertEqual(history_cursor(self.config, "perlmutter"), cursor)
        self.assertIn("incomplete", result["sources"][0]["message"])

    def test_receipts_bound_to_site_and_unambiguous_job(self):
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute(SCHEMA)
            db.executemany("""INSERT INTO submissions(machine,scheduler,job_id,root,project_uid,
                target_uid,target_kind,submitted_at) VALUES(?,?,?,?,'study',?,'simulation','2026-01-02T11:59:00Z')""",
                [("polaris", "pbs", "42.aurora", "/flare/run", "wrong"),
                 ("aurora", "pbs", "42.aurora", "/flare/run", "pbs"),
                 ("perlmutter", "slurm", "10", "/pscratch/run", "slurm"),
                 ("perlmutter", "slurm", "11", "/pscratch/run", "ambiguous")])
        before = self.ledger.read_bytes()
        self.rows = [slurm(), slurm("11"), slurm("11", sluid="s304")]
        with patch("os.path.realpath", side_effect=lambda path: self.assertEqual(path, "/home/alice") or "/physical/home"):
            self.check_history("aurora")
            results = self.check_history("perlmutter")
        self.assertEqual(len(results["sources"]), 2)
        self.assertEqual(self.calls[0][-2], "aurora.alcf.anl.gov")
        with history_store(self.config) as db:
            self.assertEqual({r[0] for r in db.execute("SELECT receipt_uid FROM hpc_jobs")}, {"pbs", "slurm", None})
        self.assertEqual(before, self.ledger.read_bytes())

    def test_unregistered_machine_and_spoofed_inventory_rejected(self):
        for machine in ("unknown", "a@perlmutter", ["polaris"]):
            with self.assertRaises(ValueError):
                self.check_history(machine)
        self.assertFalse(self.calls)
        with patch.object(folder_actions, "_remote", return_value=dict(machine="aurora")):
            with self.assertRaises(ValueError):
                self.check_history("polaris")
