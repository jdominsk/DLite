"""Exercise the standalone login-host wrapper without contacting a scheduler."""
import io
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dlite.tools import dlite_submit


class DqsubSmokeTests(unittest.TestCase):
    def test_dqsub_forwards_pbs_arguments_and_records_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            dlite = home / ".dlite"
            tools = dlite / "bin"
            tools.mkdir(parents=True)
            wrapper = Path(dlite_submit.__file__)
            (tools / wrapper.name).symlink_to(wrapper)
            (tools / "python3").symlink_to(sys.executable)
            # This directory is the entire PATH. No host scheduler is reachable.
            env = {"HOME": str(home), "DLITE_HOME": str(dlite), "PATH": str(tools)}
            qsub = tools / "qsub"
            qsub.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" >> calls\necho 901.server\n")
            qsub.chmod(0o700)
            pool = home / "pool"
            pool.mkdir()
            (pool / "datamak_pool.json").write_text(json.dumps({
                "machine": "aurora", "project_uid": "project", "pool_uid": "pool",
                "pool_root": str(pool),
            }))
            (pool / "batch.pbs").write_text("#PBS -l select=8\n")
            command = wrapper.with_name("dqsub")
            db = dlite / "operations.sqlite"
            subprocess.run([command, "--help"], env=env, cwd=pool, check=True, capture_output=True)
            self.assertFalse((pool / "calls").exists())
            self.assertFalse(db.exists())

            flags = ["-v", "LABEL=two words", "-W", "depend=afterok:42.server", "batch.pbs"]
            with patch.dict(os.environ, {"DLITE_HOME": str(dlite)}):
                dlite_submit.prepare_target(("aurora", "pbs", "project", "pool", "pool", str(pool)),
                                            "2026-12-22T15:00:00Z")
            result = subprocess.run([command, *flags], env=env, cwd=pool, check=True,
                                    capture_output=True, text=True)
            self.assertEqual(result.stdout, "901.server\n")
            self.assertEqual((pool / "calls").read_text().splitlines(), flags)
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute(
                    "SELECT target_uid, job_id, dependency, nodes FROM submissions"
                ).fetchall(), [("pool", "901.server", "afterok:42.server", 8)])


class SubmitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / ".dlite" / "operations.sqlite"
        home = patch.dict(os.environ, {"DLITE_HOME": str(self.db.parent)})
        home.start()
        self.addCleanup(home.stop)
        launch = patch.object(dlite_submit.subprocess, "run")
        self.launch = launch.start()
        self.addCleanup(launch.stop)
        self.job = "901.pbs-01.cluster.example"
        self.when = "2026-12-22T15:00:00Z"
        self.launch.return_value = subprocess.CompletedProcess([], 0, self.job + "\n")
        self.pool = self.root / "datamak_pool.json"
        self.identity = ("aurora", "pbs", "project", "pool", "pool", str(self.root))
        self.pool.write_text(json.dumps({"machine": "aurora", "pool_uid": "pool",
                                         "project_uid": "project", "pool_root": str(self.root)}))

    def invoke(self, *args):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            try:
                code = dlite_submit.main(["--root", str(self.root), *args])
            except SystemExit as exc:
                code = exc.code
        return code, output.getvalue(), error.getvalue()

    def rows(self):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT * FROM submissions ORDER BY submitted_at").fetchall()

    def test_pbs_flags_unchanged_and_only_resources_saved(self):
        dlite_submit.prepare_target(self.identity, self.when)
        (self.root / "batch.pbs").write_text(
            "#!/bin/bash\n#PBS -l walltime=12:00:00\n#PBS -l select=128\n"
            "echo started\n#PBS -l walltime=24:00:00\n")
        flags = ["-W", "depend=afterok:42.server", "-v", "SECRET=private value",
                 "-l", "select=8:ngpus=6", "batch.pbs"]
        self.assertEqual(self.invoke("--", *flags), (0, self.job + "\n", ""))
        self.launch.assert_called_once_with(["qsub", *flags], cwd=self.root,
                                            stdout=subprocess.PIPE, universal_newlines=True)
        row, = self.rows()
        self.assertEqual(row[:7], (*self.identity, self.job))
        self.assertRegex(row[7], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(row[8:], ("afterok:42.server", 8, "12:00:00"))
        self.assertNotIn(b"private value", self.db.read_bytes())

    def test_site_names_match_the_catalog_and_aliases_do_not_change_identity(self):
        from dlite.core.hpc_sites import HOSTS, SITES, site_id
        from dlite.core.run_evidence import catalog_machine_id
        for machine, host in HOSTS.items():
            self.assertEqual(SITES[machine], "slurm" if machine == "perlmutter" else "pbs")
            for alias in (machine, host.upper(), "owner@" + host + "."):
                self.assertEqual(site_id(alias), machine)
                self.assertEqual(catalog_machine_id(alias), machine)
        self.assertIsNone(site_id("aurora.unrelated.test"))
        self.assertIsNone(site_id("host@other@aurora"))
        dlite_submit.prepare_target(self.identity, self.when)
        marker = json.loads(self.pool.read_text())
        marker.update(machine="WEST", target_machine="AURORA.ALCF.ANL.GOV")
        self.pool.write_text(json.dumps(marker))
        self.assertEqual(self.invoke("--machine", "aurora", "--", "batch.pbs")[0], 0)
        self.assertEqual(self.rows()[0][:6], self.identity)
        marker["machine"] = "polaris"
        self.pool.write_text(json.dumps(marker))
        self.assertIn("conflicting machine", self.invoke("--", "batch.pbs")[2])
        self.launch.assert_called_once()

    def test_slurm_standalone_run(self):
        self.pool.unlink()
        dlite_submit.prepare_target(("perlmutter", "slurm", "p", "r", "simulation", str(self.root)), self.when)
        (self.root / "job.sh").write_text("#SBATCH --nodes=10\n#SBATCH -t 01:30:00\n")
        self.launch.return_value = subprocess.CompletedProcess([], 0, "451;perlmutter\n")
        flags = ["-N2", "--dependency=afterany:41,afterok:42", "job.sh"]
        self.assertEqual(self.invoke("--machine", "perlmutter", "--project-uid", "p",
                                     "--run-uid", "r", "--", *flags), (0, "451\n", ""))
        self.launch.assert_called_once_with(["sbatch", "--parsable", *flags], cwd=self.root,
                                            stdout=subprocess.PIPE, universal_newlines=True)
        row, = self.rows()
        self.assertEqual(row[:7], ("perlmutter", "slurm", "p", "r", "simulation",
                                   str(self.root), "451"))
        self.assertEqual(row[8:], ("afterany:41,afterok:42", 2, "01:30:00"))

    def test_preparation_replay_preserves_first_time_and_accepts_root_alias(self):
        alias = self.root / "alias"
        alias.symlink_to(self.root)
        identity = (*self.identity[:-1], str(alias))
        self.assertEqual(dlite_submit.prepare_target(identity, "2026-12-22T15:00:00+00:00"), self.when)
        self.assertEqual(dlite_submit.prepare_target(self.identity, "2026-12-23T15:00:00Z"), self.when)
        with closing(sqlite3.connect(self.db)) as db:
            rows = db.execute("SELECT root, prepared_at FROM prepared_jobs").fetchall()
        self.assertEqual(rows, [(str(alias), self.when)])
        self.assertEqual(self.rows(), [])
        self.launch.assert_not_called()
        self.assertEqual(self.invoke("--", "job.pbs")[0], 0)
        self.launch.assert_called_once()
        self.assertEqual(self.rows()[0][5], str(alias))

    def test_missing_or_unrelated_preparation_never_submits(self):
        self.assertIn("prepare-job", self.invoke("--", "job.pbs")[2])
        self.assertFalse(self.db.exists())
        self.assertEqual(self.invoke("--init")[0], 0)
        self.assertIn("prepare-job", self.invoke("--", "job.pbs")[2])
        for index, alternate in [(0, "polaris"), (2, "other"), (3, "other"), (4, "simulation")]:
            with self.subTest(index=index):
                identity = list(self.identity)
                identity[index] = alternate
                dlite_submit.prepare_target(identity, self.when)
                self.assertIn("prepare-job", self.invoke("--", "job.pbs")[2])
        self.launch.assert_not_called()
        self.assertEqual(self.rows(), [])

    def test_conflicting_preparation_and_copied_marker_are_rejected(self):
        other = self.root / "other"
        other.mkdir()
        identity = (*self.identity[:-1], str(other))
        dlite_submit.prepare_target(identity, self.when)
        with self.assertRaisesRegex(ValueError, "different root"):
            dlite_submit.prepare_target(self.identity, self.when)
        self.assertIn("different root", self.invoke("--", "job.pbs")[2])
        self.pool.write_text(json.dumps({**json.loads(self.pool.read_text()), "pool_root": str(other)}))
        self.assertIn("Submission directory", self.invoke("--", "job.pbs")[2])
        self.launch.assert_not_called()
        self.assertEqual(self.rows(), [])

    def test_sidecar_fallback_and_shared_home(self):
        self.pool.write_text('{"machine":"polaris","project_uid":"p"}')
        (self.root / "datamak_lite.json").write_text('{"root_uid":"old_pool"}')
        args = ["--record-job", "123", "--submitted-at", self.when]
        self.assertEqual(self.invoke(*args), (0, "123\n", ""))
        self.assertEqual(self.rows()[0][:5], ("polaris", "pbs", "p", "old_pool", "pool"))
        self.pool.write_text('{"machine":"aurora","project_uid":"p"}')
        self.assertEqual(self.invoke(*args), (0, "123\n", ""))
        self.assertEqual(len(self.rows()), 2)
        self.launch.assert_not_called()

    def test_conflicts_stop_before_submit(self):
        for key, value in [("--machine", "polaris"), ("--scheduler", "slurm"),
                           ("--project-uid", "other"), ("--pool-uid", "other"), ("--run-uid", "pool")]:
            with self.subTest(key=key):
                self.assertEqual(self.invoke(key, value, "--", "job.pbs")[0], 2)
        (self.root / "datamak_lite.json").write_text('{"root_uid":"different"}')
        self.assertEqual(self.invoke("--", "job.pbs")[0], 2)
        self.launch.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_record_only_never_replaces_a_submission(self):
        self.assertEqual(self.invoke("--init"), (0, "", ""))
        self.assertEqual(self.rows(), [])
        args = ["--record-job", self.job, "--submitted-at"]
        self.assertEqual(self.invoke(*args, self.when, "--", "-l", "select=2", "batch.pbs")[0], 0)
        before = self.rows()
        self.assertEqual(self.invoke(*args, "2026-12-20T00:00:00+00:00")[0], 0)
        self.assertEqual(self.rows(), before)
        self.assertEqual(before[0][7:], (self.when, None, 2, None))
        self.pool.write_text('{"machine":"aurora","project_uid":"p","pool_uid":"other"}')
        self.assertEqual(self.invoke(*args, self.when)[0], 2)
        self.assertEqual(self.rows(), before)
        self.launch.assert_not_called()

    def test_scheduler_error_or_unrecognized_response_no_retry(self):
        dlite_submit.prepare_target(self.identity, self.when)
        self.launch.return_value = subprocess.CompletedProcess([], 42, "")
        self.assertEqual(self.invoke("--", "job.pbs"), (42, "", ""))
        self.launch.assert_called_once()
        self.launch.reset_mock()
        self.launch.return_value = subprocess.CompletedProcess([], 0, "unexpected")
        code, out, err = self.invoke("--", "job.pbs")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Check the queue", err)
        self.launch.assert_called_once()
        self.assertEqual(self.rows(), [])

    def test_invalid_record_only_options_never_submit(self):
        for options in [["--record-job", self.job], ["--submitted-at", self.when],
                        ["--record-job", "", "--submitted-at", ""],
                        ["--record-job", self.job, "--submitted-at", "2026-12-22T15:00:00"],
                        ["--record-job", "invalid", "--submitted-at", self.when]]:
            with self.subTest(options=options):
                self.assertEqual(self.invoke(*options, "--", "job.pbs")[0], 2)
        self.launch.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_accepted_job_survives_recording_error(self):
        dlite_submit.prepare_target(self.identity, self.when)
        with patch.object(dlite_submit, "record", side_effect=sqlite3.OperationalError("locked")):
            code, out, err = self.invoke("--", "-v", "TOKEN=private", "-W", "depend=afterok:1.pbs",
                                         "-l", "walltime=01:30:00,select=8", "batch.pbs")
        self.assertEqual((code, out), (0, self.job + "\n"))
        self.assertIn("Do not resubmit", err)
        self.assertNotIn("private", err)
        repair = shlex.split(err.splitlines()[-1])
        self.assertEqual(self.invoke(*repair[2:]), (0, self.job + "\n", ""))
        self.assertEqual(self.rows()[0][6], self.job)
        self.assertEqual(self.rows()[0][8:], ("afterok:1.pbs", 8, "01:30:00"))
        self.launch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
