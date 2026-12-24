import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dlite.menubar.status_sync_prepared import read_preparations
from dlite.tools.dlite_submit import PREPARATION_SCHEMA, SCHEMA, job_number


PREPARED = "2025-01-02T10:00:00Z"
SUBMITTED = "2025-01-02T11:00:00Z"
STARTED = "2025-01-02T12:00:00Z"
OBSERVED = "2025-01-02T13:00:00.000000+00:00"


class PreparedReaderTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(os.environ, DLITE_HOME=directory.name)
        env.start()
        self.addCleanup(env.stop)
        self.path = Path(directory.name) / "operations.sqlite"
        self.target = {"target_uid": "pool", "target_kind": "pool", "root": "/scan", "prepared_at": PREPARED}
        self.registered = {"target_uid": "pool", "registered": True}
        self.accepted = dict(self.registered, job_id="17.host", submitted_at=SUBMITTED)

    def prepare(self, machine="polaris", scheduler="pbs"):
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute(PREPARATION_SCHEMA)
        self.db.execute("INSERT INTO prepared_jobs VALUES (?, ?, 'P', 'pool', 'pool', '/scan/./', ?)",
                        (machine, scheduler, PREPARED))

    def receipts(self):
        self.db.execute(SCHEMA)
        self.db.execute("""INSERT INTO submissions
            (machine, scheduler, project_uid, target_uid, target_kind, root, job_id, submitted_at)
            VALUES ('polaris','pbs','P','pool','pool','/scan','17.host',?)""", (SUBMITTED,))

    def observe(self, job_id="17.host", state="R", code=None, machine="polaris", scheduler="pbs"):
        self.db.execute("""CREATE TABLE IF NOT EXISTS job_observations (
            machine TEXT, scheduler TEXT, job_id TEXT, job_state TEXT, status_at TEXT, exit_code INTEGER,
            observed_at TEXT, PRIMARY KEY (machine, scheduler, job_id))""")
        self.db.execute("INSERT OR REPLACE INTO job_observations VALUES (?,?,?,?,?,?,?)",
                        (machine, scheduler, job_id, state, STARTED, code, OBSERVED))

    def read(self, **changes):
        return read_preparations("polaris", "P", [dict(self.target, **changes)])[0]

    def test_missing_database_registration_and_receipt_are_distinct(self):
        missing = dict(self.registered, registered=False)
        self.assertEqual(self.read(), missing)
        self.assertFalse(self.path.exists())
        self.prepare()
        self.assertEqual(self.read(), self.registered)
        self.receipts()
        self.assertEqual(self.read(), self.accepted)
        self.db.execute("DROP TABLE prepared_jobs")
        self.assertEqual(self.read(), missing)

    def test_reads_every_target_from_database_only_and_preserves_observation_time(self):
        self.prepare()
        self.receipts()
        self.observe()
        self.db.execute("INSERT INTO prepared_jobs VALUES ('polaris','pbs','P','simulation','run','/run',?)",
                        (PREPARED,))
        targets = [dict(self.target, target_uid="run", target_kind="simulation", root="/run"),
                   self.target, dict(self.target, target_uid="absent")]
        original = self.path.read_bytes()
        with patch("subprocess.run", side_effect=AssertionError("Expected database-only lookup")):
            result = read_preparations("polaris", "P", targets)
        self.assertEqual(result, [
            {"target_uid": "run", "registered": True},
            dict(self.accepted, job_state="R", status="RUNNING", status_at=STARTED, observed_at=OBSERVED,
                 exit_code=None),
            {"target_uid": "absent", "registered": False},
        ])
        self.assertEqual(self.path.read_bytes(), original)

    def test_identity_and_time_conflicts_do_not_leak_other_evidence(self):
        self.prepare()
        self.receipts()
        self.observe()
        for change in ({"root": "/scan-2"}, {"target_kind": "simulation"}, {"prepared_at": SUBMITTED}):
            self.assertFalse(self.read(**change)["registered"])
        for machine, project in (("aurora", "P"), ("polaris", "other")):
            self.assertFalse(read_preparations(machine, project, [self.target])[0]["registered"])
        self.db.execute("UPDATE job_observations SET observed_at=?", (PREPARED,))
        self.assertEqual(self.read(), self.accepted)
        self.db.execute("UPDATE submissions SET root='/scan/other'")
        self.assertEqual(self.read(), self.registered)
        self.db.execute("UPDATE submissions SET root='/scan', submitted_at='2025-01-01T10:00:00Z'")
        self.assertEqual(self.read(), self.registered)

    def test_multiple_receipts_are_never_chosen_by_age(self):
        self.prepare()
        self.receipts()
        self.observe(state="F", code=-29)
        self.assertEqual(self.read()["status"], "INTERRUPTED")
        self.db.execute("""INSERT INTO submissions
            (machine, scheduler, project_uid, target_uid, target_kind, root, job_id, submitted_at)
            VALUES ('polaris','pbs','P','pool','pool','/scan','18.host',?)""", (STARTED,))
        self.assertEqual(self.read(), self.registered)
        self.observe("18.host", "Q")
        self.assertEqual(self.read()["job_id"], "18.host")
        self.observe("17.host", "R")
        self.assertEqual(self.read(), self.registered)
        self.observe("18.host", "F", 0)
        self.assertEqual(self.read()["job_id"], "17.host")
        self.observe("17.host", "F", 0)
        self.assertEqual(self.read(), self.registered)

    def test_pbs_receipts_keep_exact_array_index_and_server(self):
        self.prepare()
        self.receipts()
        self.observe("17.host", "F", 0)
        self.observe("17[4].host", "R")
        self.observe("17[3].other", "R")
        for job in ("17", "17[]", "17[3]", "17[].host", "17[3].host", "17[3].pbs-01.anl.gov"):
            with self.subTest(job=job):
                self.db.execute("UPDATE submissions SET job_id=?", (job_number("pbs", job),))
                self.assertEqual(self.read(), dict(self.accepted, job_id=job))
                self.observe(job)
                self.assertEqual(self.read()["status"], "RUNNING")
        for job in ("17[3-5].host", "17[3]x.host", "17[3].", "17.host/other", "17.host\n"):
            with self.subTest(job=job):
                with self.assertRaises(ValueError):
                    job_number("pbs", job)
                self.db.execute("UPDATE submissions SET job_id=?", (job,))
                self.assertEqual(self.read(), self.registered)

    def test_slurm_observation_requires_same_machine_and_scheduler(self):
        self.prepare("perlmutter", "slurm")
        self.receipts()
        self.db.execute("UPDATE submissions SET machine='perlmutter', scheduler='slurm', job_id='712'")
        self.observe("712", "R")
        self.assertEqual(read_preparations("perlmutter", "P", [self.target])[0],
                         dict(self.accepted, job_id="712"))
        self.observe("712", "COMPLETED", 0, "perlmutter", "slurm")
        self.assertEqual(read_preparations("perlmutter", "P", [self.target])[0]["status"], "SUCCESS")
        self.db.execute("UPDATE job_observations SET exit_code=1 WHERE machine='perlmutter'")
        self.assertNotIn("status", read_preparations("perlmutter", "P", [self.target])[0])
        self.db.execute("UPDATE job_observations SET job_state='OUT_OF_MEMORY' WHERE machine='perlmutter'")
        self.assertEqual(read_preparations("perlmutter", "P", [self.target])[0]["status"], "CRASHED")
