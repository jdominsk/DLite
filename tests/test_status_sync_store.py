from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dlite.menubar.status_sync_store import read_site, reconcile_site
from dlite.menubar.status_sync_submissions import lookup_submissions
from dlite.tools.dlite_submit import SCHEMA, record


class SiteStoreTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name) / "site"
        env = patch.dict(os.environ, DLITE_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.db = self.home / "operations.sqlite"
        self.job = {"job_id": "12.host", "root": "/scan", "target_uid": "pool", "target_kind": "pool",
                    "submitted_at": "2026-12-22T02:00:00Z"}
        self.identity = json.dumps(["pool", "pool", "/scan", "/scan/pool.db", "a", "/scan/a", None, None])
        self.obs = {"status": "RUNNING", "job_id": "12.host", "case_id": "a",
                    "observed_at": "2026-12-22T03:00:00+00:00"}
        self.rows = {"run": (self.identity, self.obs)}
        self.keys = {"run": self.identity}

    def save(self, rows, *jobs, preview=False):
        return reconcile_site("polaris", "project", jobs, rows, schema=SCHEMA, preview=preview)

    def read(self):
        return read_site("polaris", "project", self.keys)

    def test_preview_then_write_and_separate_scoped_read(self):
        self.assertEqual(self.read(), [])
        counts = {"reconciled": 1, "discovered": 1}
        self.assertEqual(self.save(self.rows, self.job, preview=True), {**counts, "observations": [self.obs]})
        self.assertFalse(self.home.exists())
        self.assertEqual(self.save(self.rows, self.job), counts)
        self.assertEqual(self.save(self.rows, self.job), {"reconciled": 0, "discovered": 0})
        receipts = lookup_submissions("polaris", "pbs", "project", [self.job])
        self.assertEqual(receipts["pool"][0]["submitted_at"], self.job["submitted_at"])
        original = self.db.read_bytes()
        self.assertEqual(self.read(), [self.obs])
        self.assertFalse(read_site("aurora", "project", self.keys))
        self.assertFalse(read_site("polaris", "other", self.keys))
        self.assertFalse(read_site("polaris", "project", {"run": "changed"}))
        self.assertFalse(read_site("polaris", "project", {"other": self.identity}))
        self.assertFalse(self.save({"run": (self.identity, None)}, preview=True)["observations"])
        self.assertEqual(self.db.read_bytes(), original)

    def test_conflicting_receipt_only_blocks_its_own_rows(self):
        record(("polaris", "pbs", "other", "pool", "pool", "/scan", "12.host",
                self.job["submitted_at"], "afterok:8.host", 10, "01:00:00"))
        other = {**self.obs, "case_id": "b", "job_id": "13.host"}
        keys = {**self.keys, "other": json.dumps(["pool", "pool", "/scan", "/scan/pool.db", "b"])}
        rows = {**self.rows, "other": (keys["other"], other)}
        self.assertEqual(self.save(rows, self.job, preview=True),
                         {"reconciled": 1, "discovered": 0, "observations": [other]})
        self.assertFalse(self.read())
        self.assertEqual(self.save(rows), {"reconciled": 1, "discovered": 0})
        self.assertEqual(read_site("polaris", "project", keys), [other])
        receipts = lookup_submissions("polaris", "pbs", "other", [self.job])
        self.assertEqual(receipts["pool"][0]["nodes"], 10)

    def test_owner_requires_matching_pool_and_canonical_root(self):
        self.save({}, self.job)
        for kind, uid, root in [("simulation", "pool", "/scan"), ("pool", "other", "/scan"),
                                ("pool", "pool", "/another")]:
            rows = {"run": (json.dumps([kind, uid, root]), self.obs)}
            self.assertEqual(self.save(rows)["reconciled"], 0)
        rows = {"run": (json.dumps(["pool", "pool", "/scan/./"]), self.obs)}
        self.assertEqual(self.save(rows)["reconciled"], 1)

    def test_pull_checks_receipts_recorded_after_a_worker_observation(self):
        self.save(self.rows)
        self.assertEqual(self.read(), [self.obs])
        record(("polaris", "pbs", "project", "different", "pool", "/scan", "12.host",
                self.job["submitted_at"], None, None, None))
        self.assertFalse(self.read())
        delayed = {**self.obs, "job_id": "11.host", "observed_at": "2026-12-22T01:00:00Z"}
        self.assertFalse(self.save({"run": (self.identity, delayed)}, preview=True)["observations"])

    def test_stale_result_and_invalidation_preserve_latest_timestamp(self):
        self.save(self.rows)
        old = {"run": (self.identity, {**self.obs, "observed_at": "2026-12-22T01:00:00Z"})}
        self.assertEqual(self.save(old, preview=True)["observations"], [self.obs])
        self.save({"run": ("different", None)})
        self.assertEqual(self.read(), [self.obs])
        self.save({"run": (self.identity, None)})
        self.save(old)
        self.assertFalse(self.read())
        with closing(sqlite3.connect(self.db)) as db:
            stamp, = db.execute("SELECT observed_at FROM run_observations").fetchone()
            self.assertEqual(stamp, "2026-12-22T03:00:00.000000+00:00")
        new = {**self.obs, "observed_at": "2026-12-22T03:00:01Z", "status": "SUCCESS"}
        self.save({"run": (self.identity, new)})
        self.assertEqual(self.read(), [new])

    def test_failure_rolls_back_both_tables(self):
        self.save({})
        invalid = {**self.rows, "second": (self.identity, {**self.obs, "observed_at": "invalid"})}
        with self.assertRaises(ValueError):
            self.save(invalid, self.job)
        self.assertFalse(self.read())
        self.assertFalse(lookup_submissions("polaris", "pbs", "project", [self.job]))
