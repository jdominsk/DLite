from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dlite.menubar.status_sync_store import cached_terminal_jobs, project_observations, read_site, reconcile_site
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

    def test_known_tokens_suppress_poll_time_only_and_share_project_scope(self):
        self.save(self.rows, self.job)
        first, = read_site("polaris", "project", self.keys, known={})
        known = {"run": first.pop("_site_token")}
        self.assertEqual(first, self.obs)
        project = project_observations("polaris", "project", known={})
        self.assertEqual(project["run"], [self.identity, {**self.obs, "_site_token": known["run"]}])
        self.assertFalse(project_observations("polaris", "project", covered={"run"}, known={}))

        refreshed = dict(reversed(list(self.obs.items())), observed_at="2026-12-22T03:01:00Z")
        self.save({"run": (self.identity, refreshed)})
        unchanged = []
        self.assertFalse(read_site("polaris", "project", self.keys, known=known, unchanged=unchanged))
        self.assertEqual(unchanged, ["run"])
        self.assertFalse(project_observations("polaris", "project", known=known))
        self.assertEqual(self.read(), [refreshed])
        for minute, changes in enumerate(({"attempt_id": "retry"}, {"completed_step": 20},
                                          {"checkpoint_path": "/scan/a/restart"}), 2):
            refreshed.update(changes, observed_at=f"2026-12-22T03:0{minute}:00Z")
            self.save({"run": (self.identity, refreshed)})
            current, = read_site("polaris", "project", self.keys, known=known)
            known["run"] = current.pop("_site_token")
            self.assertEqual(current, refreshed)
        # Same evidence, different registered deck.
        changed = self.identity.replace("null, null", '"/scan/a/input", null')
        refreshed["observed_at"] = "2026-12-22T04:00:00Z"
        self.save({"run": (changed, refreshed)})
        self.assertTrue(project_observations("polaris", "project", known=known))
        self.assertFalse(read_site("polaris", "project", self.keys, known={}))

    def test_receipt_conflicts_override_tokens_and_preview_without_worker_probes(self):
        self.save(self.rows, self.job)
        token = read_site("polaris", "project", self.keys, known={})[0]["_site_token"]
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE submissions SET root='/different'")
        unchanged = []
        with patch("os.path.realpath", side_effect=AssertionError("No worker access")):
            self.assertFalse(project_observations("polaris", "project"))
            self.assertFalse(read_site("polaris", "project", self.keys, known={"run": token}, unchanged=unchanged))
            self.assertFalse(unchanged)
            self.assertFalse(self.save(self.rows, self.job, preview=True)["observations"])

    def test_slurm_receipts_preview_replay_and_reused_id(self):
        job = dict(self.job, job_id="122_3", job_state="RUNNING", observed_at=self.obs["observed_at"])
        obs = dict(self.obs, job_id=job["job_id"], submission_uid="pool", submitted_at=job["submitted_at"])
        rows = {"run": (self.identity, obs)}
        record(("perlmutter", "pbs", "other", "p", "pool", "/different", job["job_id"],
                job["submitted_at"], None, None, None))

        def reconcile(job, preview=False):
            return reconcile_site("perlmutter", "project", [job], rows, schema=SCHEMA,
                                  scheduler="slurm", preview=preview)

        self.assertEqual(reconcile(job, True), {"reconciled": 1, "discovered": 1, "observations": [obs]})
        self.assertFalse(project_observations("perlmutter", "project", scheduler="slurm"))
        self.assertEqual(reconcile(job), {"reconciled": 1, "discovered": 1})
        self.assertEqual(read_site("perlmutter", "project", self.keys, scheduler="slurm"), [obs])
        self.assertFalse(read_site("perlmutter", "project", self.keys, scheduler="pbs"))
        self.assertFalse(project_observations("aurora", "project", scheduler="slurm"))
        self.assertEqual(reconcile(job, True)["observations"], [obs])
        reused = dict(job, submitted_at="2026-12-22T02:45:00Z", observed_at="2026-12-22T04:00:00Z")
        self.assertFalse(reconcile(reused, True)["observations"])
        self.assertEqual(reconcile(reused), {"reconciled": 0, "discovered": 0})
        self.assertFalse(project_observations("perlmutter", "project", scheduler="slurm"))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT scheduler,job_id,observed_at FROM job_observations").fetchall(),
                             [("slurm", "122_3", "2026-12-22T03:00:00.000000+00:00")])

    def test_only_exact_verified_standalone_receipt_can_supply_a_new_selected_id(self):
        base = ["simulation", "run", "/scan", None, None, "/scan", None]
        job = dict(self.job, target_kind="simulation", target_uid="run")
        obs = dict(self.obs, case_id=None, run_dir="/scan", submitted_at=job["submitted_at"], submission_uid="run")
        self.save({"run": (json.dumps([*base, None]), obs)}, job)
        key = {"run": json.dumps([*base, job["job_id"]])}
        self.assertEqual(read_site("polaris", "project", key), [obs])
        for index, value in ((0, "pool"), (1, "other"), (2, "/elsewhere"), (4, "a"), (7, "13.host")):
            changed = [*base, job["job_id"]]
            changed[index] = value
            self.assertFalse(read_site("polaris", "project", {"run": json.dumps(changed)}))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM submissions")
        self.assertFalse(read_site("polaris", "project", key))
        self.save({}, job)
        self.assertEqual(read_site("polaris", "project", key), [obs])
        self.save({"run": (key["run"], None)})
        self.assertFalse(read_site("polaris", "project", key))

    def test_terminal_cache_requires_matching_standalone_receipt_allocation_and_run(self):
        job = dict(job_id="123", job_state="COMPLETED", status="SUCCESS", target_uid="run",
                   target_kind="simulation", root="/scan", submitted_at="2024-12-01T01:00:00Z",
                   status_at="2024-12-01T03:00:00Z", observed_at="2024-12-01T04:00:00Z", exit_code=0)
        obs = dict(job, submission_uid="run", run_dir="/scan", started_at="2024-12-01T02:00:00Z",
                   finished_at=job["status_at"], evidence_kind="slurm_accounting")
        identity = json.dumps(["simulation", "run", "/scan", None, None, "/scan", None, "123"])

        def cached():
            return cached_terminal_jobs("perlmutter", "slurm", ["123", "124"])

        self.assertFalse(cached())
        self.assertFalse(self.home.exists())
        pool_job = dict(job, target_uid="pool", target_kind="pool", job_id="124")
        rows = {"run": (identity, obs), "worker": (self.identity, dict(obs, submission_uid="pool", job_id="124"))}
        reconcile_site("perlmutter", "project", [job, pool_job], rows, schema=SCHEMA, scheduler="slurm")
        original = self.db.read_bytes()
        with patch("os.path.realpath", side_effect=AssertionError("No worker access")):
            result = cached()
        self.assertEqual(list(result), ["123"])
        self.assertEqual(result["123"]["finished_at"], job["status_at"])
        self.assertEqual(result["123"]["started_at"], obs["started_at"])
        self.assertFalse(cached_terminal_jobs("perlmutter", "pbs", ["123"]))
        self.assertFalse(cached_terminal_jobs("aurora", "slurm", ["123"]))
        with patch("os.getuid", return_value=-1):
            self.assertFalse(cached())
        self.assertEqual(self.db.read_bytes(), original)
        for sql in ("UPDATE submissions SET submitted_at='2024-12-01T00:00:00Z'",
                    "UPDATE submissions SET root='/other'", "UPDATE run_observations SET valid=0",
                    "UPDATE job_observations SET exit_code=1", "UPDATE job_observations SET job_state='PENDING'"):
            with self.subTest(sql=sql), closing(sqlite3.connect(self.db)) as db, db:
                db.execute(sql)
            self.assertFalse(cached())
            self.db.write_bytes(original)
