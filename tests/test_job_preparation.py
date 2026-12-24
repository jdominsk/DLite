"""Exercise project and site registration together using disposable SQLite databases."""

from contextlib import closing, redirect_stdout
from dataclasses import asdict
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from dlite.adapters import job_preparation as adapter
from dlite.core.job_preparation import prepare_job, registered_preparations, save_preparation_checks
from dlite.menubar.remote_quota import LOGIN_PYTHON
from dlite.core.repository import LiteRepository, ReadOnlyRepository
from dlite.tools import dlite_submit


class JobPreparationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.catalog = Path(temp.name) / "catalog.sqlite"
        self.site = Path(temp.name) / "site" / "operations.sqlite"
        for change in (patch.dict(os.environ, DLITE_HOME=str(self.site.parent)),
                       patch.object(dlite_submit.subprocess, "run", side_effect=AssertionError("Unexpected launch"))):
            change.start()
            self.addCleanup(change.stop)
        with LiteRepository(self.catalog) as repo:
            for uid in ("study", "other"):
                repo.upsert_entity(uid=uid, name=uid, type="project")
            for uid, kind, path, machine in (
                ("scan", "pool", "/grand/scan/pool.db", "polaris"),
                ("worker", "simulation", "/grand/scan/worker", "polaris"),
                ("single", "simulation", "/pscratch/single/input.in", "perlmutter"),
                ("foreign", "simulation", "/grand/foreign", "polaris"),
                ("local", "simulation", "/Users/test/local", "polaris"),
                ("unsupported", "simulation", "/remote/run", "unknown"),
            ):
                repo.upsert_entity(uid=uid, type=kind, name=uid, status="PENDING", path=path,
                                   metadata={"machine": machine})
                repo.add_relation(source_uid=uid, relation_type="member_of",
                                  target_uid="other" if uid == "foreign" else "study")
            repo.add_relation(source_uid="worker", relation_type="member_of", target_uid="scan")

    def jobs(self):
        with ReadOnlyRepository(self.catalog) as repo:
            return registered_preparations(repo, "study")

    def events(self):
        with ReadOnlyRepository(self.catalog) as repo:
            return [json.loads(row[0]) for row in repo.conn.execute(
                "SELECT metadata_json FROM event WHERE event_type='job_prepared' ORDER BY id")]

    def register(self, job):
        # A separate connection must already see the committed event before SSH.
        self.assertIn(job, self.jobs())
        return dlite_submit.prepare_target(job.identity, job.prepared_at)

    @staticmethod
    def confirmed(job):
        return {**asdict(job), "last_check": {"target_uid": job.target_uid, "registered": True}}

    def test_pool_and_standalone_have_matching_registrations_without_submission(self):
        pool = prepare_job(self.catalog, "study", "scan", "pool", self.register)
        single = prepare_job(self.catalog, "study", "single", "simulation", self.register)
        self.assertEqual(pool.identity, ("polaris", "pbs", "study", "scan", "pool", "/grand/scan"))
        self.assertEqual(single.identity,
                         ("perlmutter", "slurm", "study", "single", "simulation", "/pscratch/single"))
        self.assertEqual(self.events(), [self.confirmed(pool), self.confirmed(single)])
        with closing(sqlite3.connect(self.site)) as db:
            rows = db.execute("""SELECT machine, scheduler, project_uid, target_uid, target_kind, root, prepared_at
                                 FROM prepared_jobs ORDER BY target_uid""").fetchall()
            self.assertEqual(rows, [(*job.identity, job.prepared_at) for job in (pool, single)])
            self.assertEqual(db.execute("SELECT count(*) FROM submissions").fetchone()[0], 0)

    def test_registration_uses_recorded_account_and_invalidates_evidence_after_account_change(self):
        host = "alice@polaris.alcf.anl.gov"
        with LiteRepository(self.catalog) as repo, repo.conn as db:
            db.execute("UPDATE entity SET path=? WHERE uid='scan'", (f"ssh://{host}/grand/scan/pool.db",))
        home = self.catalog.parent
        tools = home / ".dlite" / "bin"
        tools.mkdir(parents=True)
        (tools / "dlite_submit.py").symlink_to(dlite_submit.__file__)

        def ssh(command, **options):
            self.assertEqual(command[-2:], [host, LOGIN_PYTHON])
            with redirect_stdout(StringIO()) as output:
                exec(options["input"], {})
            return CompletedProcess(command, 0, stdout=output.getvalue())

        with (patch.dict(os.environ, HOME=str(home)),
              patch.object(adapter, "connection_options", return_value=()) as connection,
              patch.object(adapter.subprocess, "run", side_effect=ssh)):
            job = prepare_job(self.catalog, "study", "scan", "pool", adapter.register_site)
        connection.assert_called_once_with(host)
        self.assertEqual(job.host, host)
        self.assertEqual(job.identity, ("polaris", "pbs", "study", "scan", "pool", "/grand/scan"))
        self.assertEqual(self.jobs(), (job,))
        self.assertEqual(self.events(), [self.confirmed(job)])
        with LiteRepository(self.catalog) as repo, repo.conn as db:
            db.execute("UPDATE entity SET path='/grand/scan/pool.db', metadata_json=? WHERE uid='scan'",
                       (json.dumps({"machine": "polaris", "ssh_host": "bob@polaris"}),))
        self.assertFalse(self.jobs())
        save_preparation_checks(self.catalog, "study", (job,), [{"target_uid": "scan", "registered": False}])
        self.assertEqual(self.events(), [self.confirmed(job)])
        changed = prepare_job(self.catalog, "study", "scan", "pool", self.register, dry_run=True)
        self.assertEqual(changed.host, "bob@polaris")

    def test_retry_after_ssh_failure_and_lost_reply_uses_one_event(self):
        def offline(job):
            self.assertIn(job, self.jobs())
            raise OSError("Login unavailable")

        def lost_reply(job):
            self.register(job)
            raise OSError("Connection lost after registration")

        with self.assertRaisesRegex(ValueError, "Recorded centrally"):
            prepare_job(self.catalog, "study", "scan", "pool", offline)
        original, = self.jobs()
        self.assertFalse(self.site.exists())
        with self.assertRaisesRegex(ValueError, "Retry prepare-job"):
            prepare_job(self.catalog, "study", "scan", "pool", lost_reply)
        self.assertEqual(self.events(), [asdict(original)])
        self.assertEqual(prepare_job(self.catalog, "study", "scan", "pool", self.register), original)
        self.assertEqual(self.events(), [self.confirmed(original)])
        with closing(sqlite3.connect(self.site)) as db:
            self.assertEqual(db.execute("SELECT prepared_at FROM prepared_jobs").fetchall(),
                             [(original.prepared_at,)])

    def test_dry_run_and_invalid_targets_never_contact_site_or_change_catalog(self):
        before = self.catalog.read_bytes()
        register = Mock()
        job = prepare_job(self.catalog, "study", "scan", "pool", register, dry_run=True)
        self.assertEqual(job.root, "/grand/scan")
        for uid, kind in (("foreign", "simulation"), ("worker", "simulation"), ("scan", "simulation"),
                          ("single", "pool"), ("local", "simulation"), ("unsupported", "simulation")):
            with self.subTest(uid=uid), self.assertRaises(ValueError):
                prepare_job(self.catalog, "study", uid, kind, register)
        register.assert_not_called()
        self.assertEqual(before, self.catalog.read_bytes())
        self.assertFalse(self.site.exists())

    def test_save_only_current_verified_allocation_evidence_without_updating_workers(self):
        pool = prepare_job(self.catalog, "study", "scan", "pool", self.register)
        evidence = {"target_uid": "scan", "registered": True, "observed_at": pool.prepared_at,
                    "job_id": "42.pbs", "status": "RUNNING", "job_state": "R"}
        for replies in ([], [evidence, evidence], [{**evidence, "target_uid": "other"}],
                        [{"target_uid": "scan", "registered": None}]):
            with self.subTest(replies=replies), self.assertRaises(ValueError):
                save_preparation_checks(self.catalog, "study", (pool,), replies)
        self.assertEqual(self.events(), [self.confirmed(pool)])
        for reply in (evidence, evidence,
                      {**evidence, "status": "PENDING", "job_state": "Q", "observed_at": "2000-01-01T00:00:00Z"}):
            save_preparation_checks(self.catalog, "study", (pool,), [reply])
        self.assertEqual(prepare_job(self.catalog, "study", "scan", "pool", self.register), pool)
        self.assertEqual(self.events(), [{**asdict(pool), "last_check": evidence}])
        missing = {"target_uid": "scan", "registered": False}
        save_preparation_checks(self.catalog, "study", (pool,), [missing])
        self.assertEqual(self.events(), [{**asdict(pool), "last_check": missing}])
        self.assertEqual(prepare_job(self.catalog, "study", "scan", "pool", self.register), pool)
        self.assertEqual(self.events(), [self.confirmed(pool)])
        with ReadOnlyRepository(self.catalog) as repo:
            for uid in ("scan", "worker"):
                self.assertEqual(repo.get_entity(uid)["status"], "PENDING")
        self.assertEqual(self.jobs(), (pool,))

    def test_changed_catalog_root_invalidates_previously_selected_preparation(self):
        single = prepare_job(self.catalog, "study", "single", "simulation", self.register)
        with LiteRepository(self.catalog) as repo, repo.conn as db:
            db.execute("UPDATE entity SET path='/pscratch/moved' WHERE uid='single'")
        self.assertEqual(self.jobs(), ())
        save_preparation_checks(self.catalog, "study", (single,), [{"target_uid": "single", "registered": True}])
        self.assertEqual(self.events(), [self.confirmed(single)])

    def test_standalone_becoming_a_pool_member_is_no_longer_an_independent_job(self):
        prepare_job(self.catalog, "study", "single", "simulation", self.register)
        for key in ("pool_uid", "parent_pool_uid"):
            with LiteRepository(self.catalog) as repo, repo.conn as db:
                db.execute("UPDATE entity SET metadata_json=? WHERE uid='single'",
                           (json.dumps({"machine": "perlmutter", key: "parent"}),))
            self.assertFalse(self.jobs())
            with self.assertRaisesRegex(ValueError, "parent pool"):
                prepare_job(self.catalog, "study", "single", "simulation", self.register)
        with LiteRepository(self.catalog) as repo, repo.conn as db:
            db.execute("UPDATE entity SET metadata_json=? WHERE uid='single'",
                       (json.dumps({"machine": "perlmutter"}),))
            repo.add_relation(source_uid="single", relation_type="member_of", target_uid="scan")
        self.assertFalse(self.jobs())
