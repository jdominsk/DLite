"""Polaris launch history and discovery share one mocked owner query."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dlite.core.hpc_history import history_due, list_folders, save_history
from dlite.menubar import status_sync_polaris as pbs
from dlite.menubar.folder_actions import history_source


def reply(text, code=0, stderr=b""):
    return SimpleNamespace(stdout=text.encode(), returncode=code, stderr=stderr)


def details(jobs, code=0):
    return reply(json.dumps({"Jobs": jobs}), code)


def job(state="R", **extra):
    return {"Job_Owner": "person@login", "Job_Name": "scan", "Submit_Host": "login",
            "ctime": 1767358800, "stime": 1767358860, "job_state": state, **extra}


class PBSHistoryTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.config = Path(home.name)
        env = patch.dict(os.environ, DLITE_HOME=home.name)
        env.start()
        self.addCleanup(env.stop)
        owner = patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name="person"))
        owner.start()
        self.addCleanup(owner.stop)

    def test_only_launched_owned_jobs_without_filesystem_probes_or_environment(self):
        jobs = {
            "1.site": job(Variable_List={"PBS_O_WORKDIR": "/grand/scan/./", "TOKEN": "private"},
                          Submit_arguments="private command"),
            "2.site": job("F", obittime=1767358920, Output_Path="login:/grand/scan/scan.o2",
                          Error_Path="login:/grand/scan/scan.e2"),
            "3.site": job("F", history_timestamp=1767358920, Output_Path="login:/grand/scan/scan.o3",
                          Error_Path="login:/different/scan.e3"),
            "4.site": job("F", stime=None, substate=91, obittime=1767358920),
            "5.site": job("Q"),
            "6.site": job("H"),
            "7.site": job("W"),
            "8.site": job(Job_Owner="other@login"),
            "9.site": job("F", stime=0, Exit_status=0),
        }
        with (patch.object(pbs.subprocess, "run", side_effect=[
                  reply("\n".join(jobs)), details({**jobs, "10.site": job()})]) as run,
              patch("os.path.realpath", side_effect=AssertionError("No symlink resolution")),
              patch("os.stat", side_effect=AssertionError("No path checks")),
              patch("os.scandir", side_effect=AssertionError("No directory scans"))):
            history = pbs.pbs_history()
        self.assertEqual(run.call_count, 2)
        self.assertTrue(history["complete"])
        self.assertEqual((history["machine"], history["owner"]), ("polaris", "person"))
        self.assertTrue(history["checked_at"].endswith("Z"))
        first, second, third = history["jobs"]
        self.assertEqual(first, {
            "job_id": "1.site", "owner": "person", "job_name": "scan", "state": "R",
            "submitted_at": "2026-01-02T13:00:00Z", "started_at": "2026-01-02T13:01:00Z",
            "path": "/grand/scan", "source": "pbs_workdir",
        })
        self.assertEqual((second["path"], second["source"]), ("/grand/scan", "pbs_output_paths"))
        self.assertEqual(second["ended_at"], "2026-01-02T13:02:00Z")
        self.assertEqual((third["job_id"], third["path"], third["source"]), ("3.site", None, None))
        self.assertNotIn("private", json.dumps(history))

    def test_streamed_reader_reuses_selection_and_details_in_either_order(self):
        source = history_source("polaris")
        target = {"root": "/scan", "target_kind": "pool", "target_uid": "test"}
        for history_first in (False, True):
            reader = {}
            exec(compile(source, "<pbs-reader>", "exec"), reader)
            history, discover = reader["pbs_history"], reader["discover_pbs_jobs"]
            with self.subTest(history_first=history_first), patch.object(pbs.subprocess, "run", side_effect=[
                reply("17.site"), details({"17.site": job(Variable_List={"PBS_O_WORKDIR": "/scan"})}),
            ]) as run:
                self.assertIsNone(history(only_cached=True))
                run.assert_not_called()
                if history_first:
                    self.assertTrue(history()["complete"])
                self.assertEqual(discover([target])["test"]["job_id"], "17.site")
                self.assertEqual(discover([dict(target, target_uid="other")])["other"]["job_id"], "17.site")
                self.assertEqual(history(only_cached=True)["jobs"][0]["job_id"], "17.site")
                self.assertEqual(history(), history(only_cached=True))
                self.assertEqual([c.args[0][0] for c in run.call_args_list], ["qselect", "qstat"])

    def test_busy_owner_shares_one_selection_with_batched_history_in_either_order(self):
        ids = [f"{n}.site" for n in range(257)]
        target = {"root": "/scan", "target_kind": "simulation", "target_uid": "case"}
        first = {jid: job() for jid in ids[:256]}
        last = {ids[-1]: job(Variable_List={"PBS_O_WORKDIR": "/scan"})}
        for history_first in (False, True):
            reader = {}
            exec(compile(history_source("polaris"), "<pbs-reader>", "exec"), reader)
            history, discover = reader["pbs_history"], reader["discover_pbs_jobs"]
            with self.subTest(history_first=history_first), patch.object(pbs.subprocess, "run", side_effect=[
                reply("\n".join(ids)), details(first), details(last)
            ]) as run:
                if not history_first:
                    self.assertEqual(discover([target]), {})
                    self.assertIsNone(history(only_cached=True))
                    run.assert_called_once()
                result = history()
                self.assertTrue(result["complete"])
                self.assertEqual([row["job_id"] for row in result["jobs"]], ids)
                self.assertEqual(result["jobs"][-1]["path"], "/scan")
                self.assertEqual(discover([target]), {})
                self.assertEqual(result, history(only_cached=True))
                self.assertEqual(result, history())
                commands = [call.args[0] for call in run.call_args_list]
                self.assertEqual([cmd[0] for cmd in commands], ["qselect", "qstat", "qstat"])
                self.assertEqual(commands[1][6:], ids[:256])
                self.assertEqual(commands[2][6:], ids[256:])

    def test_busy_owner_keeps_verified_batch_on_timeout_without_discovery_or_retry(self):
        target = {"root": "/scan", "target_kind": "simulation", "target_uid": "case"}
        with patch.object(pbs, "PBS_DISCOVERY_LIMIT", 2), patch.object(pbs.subprocess, "run", side_effect=[
            reply("1.site\n2.site\n3.site"),
            details({"1.site": job(Variable_List={"PBS_O_WORKDIR": "/scan"}), "2.site": job("Q")}),
            pbs.subprocess.TimeoutExpired("qstat", 5),
        ]) as run:
            self.assertEqual(pbs.discover_pbs_jobs([target]), {})
            partial = pbs.pbs_history()
            self.assertFalse(partial["complete"])
            self.assertEqual([row["job_id"] for row in partial["jobs"]], ["1.site"])
            self.assertEqual(pbs.discover_pbs_jobs([target]), {})
            self.assertEqual(pbs.pbs_history(), partial)
            self.assertEqual(run.call_count, 3)

    def test_partial_attempts_have_short_backoff_and_do_not_extend_complete_check(self):
        def due(second):
            with patch("dlite.core.hpc_history.datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2026, 1, 3, tzinfo=timezone.utc).replace(
                    minute=second // 60, second=second % 60)
                return history_due(self.config)

        inventory = dict(machine="polaris", owner="person", jobs=[], complete=False)
        self.assertTrue(due(0))
        save_history(self.config, dict(inventory, checked_at="2026-01-03T00:00:00Z"))
        self.assertFalse(due(1))
        self.assertTrue(due(30))
        success = dict(inventory, checked_at="2026-01-03T00:01:00Z", complete=True)
        save_history(self.config, success)
        save_history(self.config, dict(inventory, checked_at="2026-01-03T00:05:00Z"))
        self.assertEqual(list_folders(self.config)["complete_at"], success["checked_at"])
        self.assertFalse(due(359))
        self.assertTrue(due(360))

    def test_empty_history_and_failed_selection_are_distinct(self):
        for response, complete in ((reply(""), True), (reply("", code=1), False),
                                   (reply("", stderr=b"job history disabled"), False),
                                   (pbs.subprocess.TimeoutExpired("qselect", 3), False)):
            with self.subTest(response=response), patch.object(pbs.subprocess, "run", side_effect=[response]) as run:
                self.assertIsNone(pbs.pbs_history(only_cached=True))
                result = pbs.pbs_history()
                self.assertIs(result["complete"], complete)
                self.assertEqual(result["jobs"], [])
                self.assertEqual(result, pbs.pbs_history(only_cached=True))
                run.assert_called_once()

    def test_partial_reply_keeps_confirmed_launch_without_discovery(self):
        target = {"root": "/scan", "target_kind": "simulation", "target_uid": "case"}
        for code in (0, 153):
            with self.subTest(code=code), patch.object(pbs.subprocess, "run", side_effect=[
                reply("1.site\n2.site"), details({"1.site": job(Variable_List={"PBS_O_WORKDIR": "/scan"})}, code),
            ]) as run:
                result = pbs.pbs_history()
                self.assertFalse(result["complete"])
                self.assertEqual([row["job_id"] for row in result["jobs"]], ["1.site"])
                self.assertFalse(pbs.discover_pbs_jobs([target]))
                self.assertEqual(run.call_count, 2)

    def test_batched_array_elements_and_requeue_preserve_native_identity(self):
        array = {"11[].site": job("B"), "11[1].site": job("X", obittime=1767358920),
                 "11[2].site": job(), "11[3].site": job("Q"), "99[2].site": job()}
        with patch.object(pbs, "PBS_DISCOVERY_LIMIT", 2), patch.object(pbs.subprocess, "run", side_effect=[
            reply("11[].site\n12.site\n13[5].site"),
            details({**array, "12.site": job(qtime=1767358850)}),
            details({"13[5].site": job()}),
        ]) as run:
            history = pbs.pbs_history()
        self.assertTrue(history["complete"])
        self.assertEqual([c.args[0][0] for c in run.call_args_list], ["qselect", "qstat", "qstat"])
        self.assertIn("-t", run.call_args_list[1].args[0])
        rows = {row["job_id"]: row for row in history["jobs"]}
        self.assertEqual(set(rows), {"11[1].site", "11[2].site", "12.site", "13[5].site"})
        self.assertEqual(rows["12.site"]["submitted_at"], "2026-01-02T13:00:00Z")
