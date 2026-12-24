"""Exercise the streamed login-side installer in disposable homes without a scheduler."""

from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dlite.tools import dlite_submit, install_recorder


SOURCE = Path(dlite_submit.__file__).read_bytes().decode("utf-8")


class RecorderInstallationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.target = self.home / ".dlite" / "bin" / "dlite_submit.py"
        self.ledger = self.home / "configured" / "operations.sqlite"
        for mock in (
            patch.dict(os.environ, HOME=str(self.home), DLITE_HOME=str(self.ledger.parent)),
            patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name="owner")),
            patch("subprocess.run", side_effect=AssertionError("Installer cannot submit jobs")),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def test_bundled_source_is_the_latest_release(self):
        self.assertEqual(hashlib.sha256(SOURCE.encode()).hexdigest(), install_recorder.RECORDER_RELEASES[-1])

    def test_default_ledger_directory_is_private(self):
        with patch.dict(os.environ, DLITE_HOME=""):
            install_recorder.ensure_recorder(SOURCE, "polaris", "owner")
        default = self.home / ".dlite"
        self.assertTrue((default / "operations.sqlite").is_file())
        self.assertEqual(default.stat().st_mode & 0o077, 0)

    def test_streamed_install_initializes_the_configured_ledger_and_preserves_both_tables(self):
        reader = {}
        exec(compile(Path(install_recorder.__file__).read_text(), "<installer>", "exec"), reader)
        ensure = reader["ensure_recorder"]
        self.assertEqual(ensure(SOURCE, "perlmutter", "owner"),
                         {"state": "installed", "machine": "perlmutter", "owner": "owner"})
        self.assertEqual(self.target.read_bytes(), SOURCE.encode())
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o700)
        self.assertFalse((self.home / ".dlite" / "operations.sqlite").exists())
        with closing(sqlite3.connect(self.ledger)) as db, db:
            for table in ("submissions", "prepared_jobs"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        identity = ("perlmutter", "slurm", "project", "case", "simulation", "/work/scan")
        stamp = "2026-12-23T00:00:00Z"
        dlite_submit.prepare_target(identity, stamp)
        dlite_submit.record((*identity, "123", stamp, None, 1, None))
        self.assertEqual(ensure(SOURCE, "perlmutter", "owner")["state"], "current")
        with closing(sqlite3.connect(self.ledger)) as db:
            self.assertEqual(db.execute("SELECT job_id FROM submissions").fetchall(), [("123",)])
            self.assertEqual(db.execute("SELECT target_uid FROM prepared_jobs").fetchall(), [("case",)])

    def test_preinstalled_current_copy_is_untouched_and_missing_table_is_added(self):
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(SOURCE.encode())
        original = self.target.stat()
        self.ledger.parent.mkdir()
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute(dlite_submit.SCHEMA)
            db.execute("INSERT INTO submissions(machine,scheduler,job_id) VALUES('polaris','pbs','42.site')")
        result = install_recorder.ensure_recorder(SOURCE, "polaris", "owner")
        self.assertEqual(result["state"], "current")
        current = self.target.stat()
        self.assertEqual((original.st_ino, original.st_mtime_ns), (current.st_ino, current.st_mtime_ns))
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])
        with closing(sqlite3.connect(self.ledger)) as db:
            self.assertEqual(db.execute("SELECT job_id FROM submissions").fetchall(), [("42.site",)])
            self.assertEqual(db.execute("SELECT count(*) FROM prepared_jobs").fetchone()[0], 0)

    def test_only_exact_prior_release_can_be_replaced_and_it_is_never_run(self):
        self.target.parent.mkdir(parents=True)
        older = b"raise AssertionError('never execute installed code')\n"
        self.target.write_bytes(older)
        releases = (hashlib.sha256(older).hexdigest(), *install_recorder.RECORDER_RELEASES)
        with patch.object(install_recorder, "RECORDER_RELEASES", releases):
            with patch("os.replace", side_effect=OSError("failed publication")), self.assertRaises(OSError):
                install_recorder.ensure_recorder(SOURCE, "aurora", "owner")
            self.assertEqual(self.target.read_bytes(), older)
            self.assertEqual(list(self.target.parent.iterdir()), [self.target])
            self.assertEqual(install_recorder.ensure_recorder(SOURCE, "aurora", "owner")["state"], "updated")
        self.assertEqual(self.target.read_bytes(), SOURCE.encode())

    def test_account_site_and_bundle_mismatches_write_nothing(self):
        for source, site, owner in ((SOURCE, "aurora", "other"), (SOURCE, "unsupported", "owner"),
                                    ("raise AssertionError('unexpected source')", "polaris", "owner")):
            with self.subTest(site=site), self.assertRaises(ValueError):
                install_recorder.ensure_recorder(source, site, owner)
            self.assertEqual(list(self.home.iterdir()), [])

    def test_custom_newer_and_symlinked_copies_are_preserved(self):
        self.target.parent.mkdir(parents=True)
        for change in ("# local customization", "# future release"):
            content = SOURCE + change
            self.target.write_text(content)
            with self.assertRaisesRegex(ValueError, "custom or newer"):
                install_recorder.ensure_recorder(SOURCE, "polaris", "owner")
            self.assertEqual(self.target.read_text(), content)
        self.target.unlink()
        alternate = self.home / "custom.py"
        alternate.write_text(SOURCE)
        self.target.symlink_to(alternate)
        with self.assertRaisesRegex(ValueError, "regular file"):
            install_recorder.ensure_recorder(SOURCE, "polaris", "owner")
        self.assertTrue(self.target.is_symlink())
        self.assertFalse(self.ledger.exists())
