"""Prepare against a temporary login host and exercise only fake scheduler binaries."""
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dlite import cli
from dlite.adapters import job_preparation
from dlite.core.repository import LiteRepository
from dlite.core.user_config import save_user_index
from dlite.tools import dlite_submit


class PreparedSubmitScriptTests(unittest.TestCase):
    project = "study $A"
    pool = "scan 'A'"
    run_uid = "single 1"

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.catalog = self.home / "catalog.sqlite"
        self.config = self.home / "config"
        self.tools = self.home / ".dlite" / "bin"
        self.site = self.tools.parent / "operations.sqlite"
        self.tools.mkdir(parents=True)
        (self.tools / "dlite_submit.py").symlink_to(dlite_submit.__file__)
        (self.tools / "python3").symlink_to(sys.executable)
        self.pbs, self.slurm = self.home / "pool A", self.home / "single"
        for change in (patch.dict(os.environ, HOME=str(self.home), DLITE_HOME=str(self.tools.parent)),
                       patch("dlite.core.run_evidence.LOCAL_PATH_PREFIXES", ())):
            change.start()
            self.addCleanup(change.stop)
        save_user_index({"schema_version": 1, "projects": [{"uid": self.project, "database": str(self.catalog)}]},
                        self.config)
        with LiteRepository(self.catalog) as repo:
            repo.upsert_entity(uid=self.project, name="Study", type="project")
            for root, uid, kind, machine in ((self.pbs, self.pool, "pool", "aurora"),
                                              (self.slurm, self.run_uid, "simulation", "perlmutter")):
                root.mkdir()
                repo.upsert_entity(uid=uid, name=uid, type=kind, path=str(root), metadata={"machine": machine})
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=self.project)
        self.hosts = []
        self.parser = cli.build_parser()

    def ssh(self, command, **kwargs):
        self.assertEqual(command[0], "/usr/bin/ssh")
        self.hosts.append(command[-2])
        try:
            with redirect_stdout(StringIO()) as output:
                exec(compile(kwargs["input"], "<login-host>", "exec"), {})
        except (OSError, ValueError, SystemExit) as exc:
            return subprocess.CompletedProcess(command, 1, stderr=str(exc))
        return subprocess.CompletedProcess(command, 0, stdout=output.getvalue())

    def prepare(self, batch=None, *, standalone=False, preview=False, error=None):
        command = ["prepare-job", "--project-uid", self.project, "--config-dir", str(self.config)]
        command += ["--run-uid", self.run_uid] if standalone else ["--pool-uid", self.pool]
        if batch is not None:
            command.append(f"--batch-script={batch}")
        if preview:
            command.append("--dry-run")
        args = self.parser.parse_args(command)
        with (patch.object(job_preparation, "connection_options", return_value=()),
              patch.object(subprocess, "run", side_effect=self.ssh),
              redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as output):
            if error:
                with self.assertRaises(SystemExit):
                    args.func(args)
                self.assertIn(error, err.getvalue())
                return
            args.func(args)
            return json.loads(output.getvalue())

    def test_markerless_pool_and_standalone_stage_once_and_forward_exact_options(self):
        cases = (
            (self.pbs, "aurora", "job.pbs", "#PBS -l select=3", "qsub", "72.server",
             ["-v", "LABEL=two words", "-W", "depend=afterok:3.server"], "afterok:3.server"),
            (self.slurm, "perlmutter", "job.slurm", "#SBATCH -N 3", "sbatch", "73;cluster",
             ["--job-name", "two words", "--dependency=afterok:4"], "afterok:4"),
        )
        for root, machine, name, directive, command, job, options, dependency in cases:
            standalone = root == self.slurm
            scheduler = self.tools / command
            scheduler.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" >> calls\necho '" + job + "'\n")
            scheduler.chmod(0o700)
            (root / name).write_text("#!/bin/sh\n" + directive + "\nexit 0\n")
            first = self.prepare(name, standalone=standalone)
            self.assertEqual(first["state"], "registered")
            submit = root / "submit.sh"
            self.assertEqual(first["submit_script"], str(submit))
            self.assertTrue(os.access(submit, os.X_OK))
            stat = submit.stat()
            self.assertEqual(self.prepare(name, standalone=standalone), first)
            self.assertEqual(submit.stat().st_ino, stat.st_ino)
            self.assertEqual(submit.stat().st_mtime_ns, stat.st_mtime_ns)
            self.assertFalse((root / "calls").exists())
            with closing(sqlite3.connect(self.site)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM prepared_jobs WHERE machine=?", (machine,)).fetchone(), (1,))
                self.assertFalse(db.execute("SELECT 1 FROM submissions WHERE machine=?", (machine,)).fetchone())
            env = {"HOME": str(self.home), "PATH": str(self.tools)}
            result = subprocess.run([str(submit), *options], cwd=self.home, env=env, text=True,
                                    capture_output=True, check=True)
            self.assertEqual(result.stdout.strip(), job.partition(";")[0])
            self.assertEqual((root / "calls").read_text().splitlines(),
                             (["--parsable"] if standalone else []) + options + [name])
            with closing(sqlite3.connect(self.site)) as db:
                row = db.execute("""SELECT project_uid, target_uid, target_kind, root, dependency, nodes
                                   FROM submissions WHERE machine=?""", (machine,)).fetchall()
                self.assertEqual(row, [(self.project, self.run_uid if standalone else self.pool,
                                        "simulation" if standalone else "pool", str(root), dependency, 3)])
        self.assertEqual(self.hosts, ["aurora.alcf.anl.gov"] * 2 + ["perlmutter.nersc.gov"] * 2)

    def test_preview_and_unsafe_names_do_not_connect_or_write(self):
        before = self.catalog.read_bytes()
        self.assertEqual(self.prepare("job.pbs", preview=True)["state"], "preview")
        for name in ("", "submit.sh", "../job", "/job", "-x", "job;foo", "x/y", "job\n"):
            with self.subTest(name=name):
                self.prepare(name, error="--batch-script")
        self.assertEqual(self.hosts, [])
        self.assertEqual(before, self.catalog.read_bytes())
        self.assertFalse(self.site.exists())
        self.assertFalse((self.pbs / "submit.sh").exists())

    def test_missing_batch_and_existing_files_are_never_replaced(self):
        self.prepare("job.pbs", error="Batch file not found")
        self.assertFalse(self.site.exists())
        self.assertFalse((self.pbs / "submit.sh").exists())
        for root in (self.pbs, self.slurm):
            (root / "job.pbs").write_text("user batch")
        (self.pbs / "submit.sh").write_text("my own submission script")
        (self.slurm / "submit.sh").symlink_to("job.pbs")
        self.prepare("job.pbs", error="Refusing to replace")
        self.prepare("job.pbs", standalone=True, error="Refusing to replace")
        self.assertEqual((self.pbs / "submit.sh").read_text(), "my own submission script")
        self.assertTrue((self.slurm / "submit.sh").is_symlink())
        self.assertEqual((self.slurm / "job.pbs").read_text(), "user batch")
        self.assertFalse(self.site.exists())

    def test_registration_without_batch_remains_available_and_missing_helper_is_actionable(self):
        with patch.dict(os.environ, HOME=str(self.home / "empty")):
            self.prepare(error="Enable Job Tracking")
        self.assertEqual(self.prepare()["state"], "registered")
        self.assertFalse((self.pbs / "submit.sh").exists())
