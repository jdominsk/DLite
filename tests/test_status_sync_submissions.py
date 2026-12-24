from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from dlite.core.project_metadata import STATUS_SYNC_OBSERVATION
from dlite.core.repository import LiteRepository, ReadOnlyRepository
from dlite.core.user_config import save_user_index
from dlite.menubar.status_sync_apply import _scoped_matches, apply_status_sync, preview_status_sync
from dlite.menubar.status_sync_plan import CaseSync, StatusSyncPlan, resolve_plan
from dlite.menubar.status_sync_submissions import (attach_submissions, choose_submission, lookup_submissions,
                                                  pull_site, reconcile_targets)
from dlite.tools.dlite_submit import SCHEMA


class SubmissionLookupTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        environment = patch.dict(os.environ, DLITE_HOME=str(self.home))
        environment.start()
        self.addCleanup(environment.stop)
        self.db = self.home / "operations.sqlite"
        self.target = {"target_uid": "pool_1", "target_kind": "pool", "root": str(self.home / "run")}

    def save(self, rows):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE submissions(machine TEXT, scheduler TEXT, project_uid TEXT, "
                       "target_uid TEXT, target_kind TEXT, root TEXT, job_id TEXT, submitted_at TEXT, "
                       "dependency TEXT, nodes INTEGER, walltime TEXT, PRIMARY KEY(machine,scheduler,job_id))")
            for row in rows:
                record = {**self.target, "machine": "aurora", "scheduler": "pbs", "project_uid": "study",
                          "submitted_at": "2026-12-22T06:14:41Z", "dependency": None, **row}
                db.execute("INSERT INTO submissions VALUES (:machine,:scheduler,:project_uid,:target_uid,"
                           ":target_kind,:root,:job_id,:submitted_at,:dependency,282,'12:00:00')", record)

    def lookup(self):
        return lookup_submissions("aurora", "pbs", "study", [self.target])

    def test_missing_or_unreadable_database_does_not_change_files(self):
        self.assertEqual(self.lookup(), {})
        self.assertFalse(self.db.exists())
        self.db.write_bytes(b"unreadable database")
        self.assertEqual(self.lookup(), {})
        self.assertEqual(self.db.read_bytes(), b"unreadable database")

    def test_exact_target_and_alias_only(self):
        root = self.home / "run"
        root.mkdir()
        alias = self.home / "link"
        alias.symlink_to(root)
        job = "71001.pbs-01.cluster.example"
        self.save([
            {"job_id": job, "root": str(alias)},
            {"job_id": "1.host", "machine": "polaris"},
            {"job_id": "2.host", "scheduler": "slurm"},
            {"job_id": "3.host", "target_kind": "simulation"},
            {"job_id": "4.host", "target_uid": "pool_2"},
            {"job_id": "5.host", "project_uid": "other"},
            {"job_id": "6.host", "root": str(root / "other")},
            {"job_id": "7.host", "submitted_at": "2026-02-30T01:01:01Z"},
            {"job_id": "8"},
        ])
        original = self.db.read_bytes()
        self.assertEqual(self.lookup(), {"pool_1": [{
            "job_id": job, "submitted_at": "2026-12-22T06:14:41Z", "dependency": None,
            "nodes": 282, "walltime": "12:00:00",
        }]})
        self.assertEqual(self.db.read_bytes(), original)

    def test_only_exact_pbs_array_elements_can_supply_live_evidence(self):
        self.save([{"job_id": job} for job in ("8[]", "8[3]", "8[].server", "8[3].server")])
        self.assertEqual([row["job_id"] for row in self.lookup()["pool_1"]], ["8[3].server"])

    def test_grand_alias_and_identical_paths_do_not_probe_the_run_directory(self):
        self.target["root"] = "/grand/study"
        self.save([{"job_id": "9.site", "machine": "polaris", "root": "/lus/grand/projects/study"},
                   {"job_id": "10.site", "machine": "polaris"}])
        with patch("os.path.realpath", side_effect=AssertionError("Unexpected path resolution")):
            found = lookup_submissions("polaris", "pbs", "study", [self.target])
        self.assertCountEqual([row["job_id"] for row in found["pool_1"]], ["9.site", "10.site"])

    def test_newest_sixteen_slurm_submissions_per_simulation(self):
        target = {**self.target, "target_kind": "simulation", "target_uid": "sim_1"}
        self.save([{**target, "scheduler": "slurm", "job_id": str(100 - i),
                    "submitted_at": f"2026-12-22T06:14:{i:02}Z"} for i in range(20)])
        result = lookup_submissions("aurora", "slurm", "study", [self.target, target])
        self.assertEqual(set(result), {"sim_1"})
        self.assertEqual([row["job_id"] for row in result["sim_1"]], [str(i) for i in range(81, 97)])

    def test_current_job_then_next_in_dependency_chain(self):
        jobs = [{"job_id": "3.host", "dependency": "afterok:2.host"},
                {"job_id": "2.host", "dependency": "afterok:1.host"},
                {"job_id": "1.host", "dependency": None}]
        states = {row["job_id"]: "PENDING" for row in jobs}
        self.assertEqual(choose_submission(jobs, states), jobs[2])
        states["1.host"] = "RUNNING"
        self.assertEqual(choose_submission(jobs, states), jobs[2])
        states["1.host"] = "COMPLETED"
        self.assertEqual(choose_submission(jobs, states), jobs[1])
        self.assertEqual(choose_submission(jobs, {"3.host": "PENDING"}), jobs[0])

    def test_missing_ambiguous_or_cyclic_jobs(self):
        jobs = [{"job_id": "1"}, {"job_id": "2"}]
        self.assertIsNone(choose_submission(jobs, {}))
        for state in ("PENDING", "RUNNING"):
            self.assertIsNone(choose_submission(jobs, {"1": state, "2": state}))
        cycle = [{"job_id": "1", "dependency": "afterok:2"}, {"job_id": "2", "dependency": "afterok:1"}]
        self.assertIsNone(choose_submission(cycle + [{"job_id": "3"}], dict.fromkeys("123", "PENDING")))


class AllocationReconciliationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        environment = patch.dict(os.environ, DLITE_HOME=directory.name)
        environment.start()
        self.addCleanup(environment.stop)
        self.db = Path(directory.name) / "operations.sqlite"
        self.target = dict(target_uid="run", target_kind="simulation", root="/work/run")
        self.job = dict(job_id="716_3", status="SUCCESS", job_state="COMPLETED", run_dir="/work/run",
                        submitted_at="2026-01-01T13:00:00Z", started_at="2026-01-01T13:01:00Z",
                        finished_at="2026-01-01T13:31:00Z", status_at="2026-01-01T13:31:00Z",
                        observed_at="2026-01-01T13:32:00Z", exit_code=0)
        self.receipts = {"run": [dict(job_id=self.job["job_id"], submitted_at=self.job["submitted_at"])]}

    def groups(self, job=None):
        return [[("run", ("simulation", "run", "/work/run", None, None, "/work/run", None, job))]]

    def attach(self, job, *, receipts=None, target=None):
        reader = Mock(return_value={self.job["job_id"]: job})
        result = attach_submissions(dict(observations=[], checked=1, skipped=1),
                                    self.receipts if receipts is None else receipts, "slurm",
                                    [target or self.target], reader, machine="perlmutter")
        reader.assert_called_once_with(["716_3"])
        return result

    def test_receipt_terminal_independent_pull_under_exact_id_and_token(self):
        result = self.attach(self.job)
        saved = reconcile_targets("perlmutter", "slurm", "study", self.groups(), [self.target],
                                  self.receipts, result, SCHEMA, "reconcile", [])
        self.assertEqual((saved["reconciled"], saved["observations"]), (1, []))
        with patch("subprocess.run", side_effect=AssertionError("No scheduler access during pull")):
            pulled = pull_site("perlmutter", "slurm", "study", self.groups("716_3"), known={})
            item, = pulled["observations"]
            self.assertEqual(item["evidence_kind"], "slurm_accounting")
            self.assertEqual(item["submission_uid"], "run")
            self.assertEqual({k: item[k] for k in self.job}, self.job)
            same = pull_site("perlmutter", "slurm", "study", self.groups("716_3"),
                             known={"run": item["_site_token"]})
            self.assertEqual((same["observations"], same["unchanged"], same["skipped"]), ([], 1, 1))
            self.assertFalse(pull_site("perlmutter", "slurm", "study", self.groups("716_4"))["observations"])

    def test_exact_slurm_active_job_without_receipt_records_allocation(self):
        job = dict(self.job, status="RUNNING", job_state="RUNNING", status_at=self.job["started_at"],
                   exit_code=None, finished_at=None)
        target = dict(self.target, job_id=job["job_id"])
        result = self.attach(job, target=target, receipts={})
        saved = reconcile_targets("perlmutter", "slurm", "study", self.groups("716_3"), [target],
                                  {}, result, SCHEMA, "refresh", [], known={})
        self.assertEqual(saved["observations"][0]["evidence"], "Slurm working directory")
        self.assertEqual((saved["discovered"], saved["reconciled"], saved["unchanged"]), (1, 1, 0))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT scheduler, job_id, job_state FROM job_observations").fetchall(),
                             [("slurm", "716_3", "RUNNING")])

    def test_wrong_job_root_reused_number_or_missing_start_cannot_update_standalone(self):
        for change in (dict(job_id="716"), dict(run_dir="/wrong"), dict(submitted_at="2026-01-01T12:57:59Z"),
                       dict(started_at=None), dict(finished_at="2026-01-01T13:00:01Z")):
            with self.subTest(change=change):
                result = self.attach(dict(self.job, **change))
                self.assertEqual((result["observations"], result["allocations"]), ([], []))
        old = dict(self.target, job_id="716_3", submitted_at="2025-01-01T13:00:00Z")
        self.assertFalse(self.attach(self.job, target=old, receipts={})["observations"])

    def test_exact_terminal_id_with_old_receipts_never_supersedes_a_newer_attempt(self):
        target = dict(self.target, job_id=self.job["job_id"])
        for offset, count in (("12:59:00", 1), ("13:00:00", 0), ("13:40:00", 0)):
            receipts = {"run": [dict(job_id="517", submitted_at=f"2026-01-01T{offset}Z")]}
            result = attach_submissions(dict(observations=[], checked=1), receipts, "slurm", [target],
                                        lambda ids: {"716_3": self.job}, machine="perlmutter")
            self.assertEqual(len(result["observations"]), count)

    def test_exact_pbs_job_rejects_conflicting_directory_even_without_creation_time(self):
        job = dict(job_id="13.aurora", status="RUNNING", job_state="R", run_dir="/other",
                   observed_at=self.job["observed_at"])
        target = dict(self.target, job_id=job["job_id"])
        result = attach_submissions(dict(observations=[job], checked=1), {}, "pbs", [target],
                                    lambda ids: {"observations": [job]}, machine="aurora")
        self.assertEqual(result["observations"], [])
        # When no local directory exists, the exact ID alone still identifies this record.
        identity = ("simulation", "run", None, None, None, None, None, "13.aurora")
        for job_id, count in (("13.aurora", 1), ("14.aurora", 0)):
            preview = reconcile_targets("aurora", "pbs", "study", [[("run", identity)]], [], {},
                                        dict(observations=[dict(job, job_id=job_id)], checked=1),
                                        SCHEMA, "preview", [])
            self.assertEqual(len(preview["observations"]), count)

    def test_aurora_receipt_terminal_and_exact_id_never_start_owner_discovery(self):
        job = dict(self.job, job_id="13[4].aurora", job_state="F")
        for exact in (False, True):
            target = dict(self.target, job_id=job["job_id"] if exact else None)
            receipts = {} if exact else {"run": [dict(job_id=job["job_id"], submitted_at=job["submitted_at"])]}
            reader = Mock(return_value={"observations": [job]})
            with self.subTest(exact=exact), patch("dlite.menubar.status_sync_submissions.discover_pbs_jobs",
                                                  side_effect=AssertionError("No owner query")):
                result = attach_submissions(dict(observations=[job] if exact else [], checked=1),
                                            receipts, "pbs", [target], reader, machine="aurora")
                saved = reconcile_targets("aurora", "pbs", "study", self.groups(target["job_id"]), [target],
                                          receipts, result, SCHEMA, "preview", [])
                reader.assert_called_once_with([job["job_id"]])
                self.assertEqual(saved["observations"][0]["evidence_kind"], "pbs_receipt")
                self.assertFalse(self.db.exists())

    def test_local_revalidation_of_exact_job_identity_and_exit(self):
        slurm = dict(self.job, submission_uid="run", evidence="Slurm accounting", evidence_kind="slurm_accounting")
        pbs = dict(self.job, submission_uid="run", job_id="13[4].aurora", job_state="F", evidence_kind="pbs_receipt")
        for machine, item, wrong in (("aurora", pbs, "13.aurora"), ("perlmutter", slurm, "716")):
            case = CaseSync("run", None, "/work/run", "RUNNING", None, job_id=item["job_id"], standalone=True)
            parts = dict(source="pbs", pbs_jobs=(case,)) if machine == "aurora" else dict(source="folders", folders=(case,))
            plan = StatusSyncPlan("study", self.db, (), 0, machine=machine, **parts)
            self.assertIn("run", _scoped_matches(plan, [item]))
            for change in (dict(job_id=wrong), dict(submission_uid="other"), dict(run_dir="/wrong"),
                           dict(job_state="FAILED"), dict(exit_code=1), dict(status="INTERRUPTED"),
                           dict(finished_at=item["started_at"]), dict(submitted_at=item["observed_at"]),
                           dict(started_at=item["observed_at"]), dict(observed_at=item["submitted_at"])):
                with self.subTest(site=machine, change=change):
                    self.assertFalse(_scoped_matches(plan, [dict(item, **change)]))
            stop = (dict(exit_code=-29) if machine == "aurora" else dict(job_state="TIMEOUT", exit_code=1))
            self.assertIn("run", _scoped_matches(plan, [dict(item, status="INTERRUPTED", **stop)]))

    def test_receipt_only_finish_and_valid_token_survive_local_preview_and_apply(self):
        catalog, config = self.db.parent / "catalog.sqlite", self.db.parent / "config"
        save_user_index({"schema_version": 1, "projects": [{"uid": "study", "database": str(catalog)}]}, config)
        with LiteRepository(catalog) as repo, repo.conn as conn:
            repo.upsert_entity(uid="study", type="project", name="Study")
            repo.upsert_entity(uid="run", type="simulation", name="One", path="/work/run", status="PREPARED",
                               metadata={"machine": "aurora", "remote_host": "person@aurora.alcf.anl.gov"})
            repo.add_relation(source_uid="run", relation_type="member_of", target_uid="study")
            conn.execute("UPDATE entity SET updated_at=datetime('now','-2 hours') WHERE uid='run'")
        plan = resolve_plan("study", config, run_uid="run", machine="aurora")
        now = datetime.now(timezone.utc).replace(microsecond=0)
        finished = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        item = dict(submission_uid="run", job_id="45.aurora", job_state="F", status="INTERRUPTED",
                    observed_at=now.isoformat(), status_at=finished, submitted_at=(now - timedelta(hours=1)).isoformat(),
                    run_dir="/work/run", evidence_kind="pbs_receipt", substate=91)
        invalid = preview_status_sync(plan, [dict(item, _site_token="x" * 64)])
        self.assertNotIn("_site_token", invalid["preview"]["records"][0]["observation"])
        preview = preview_status_sync(plan, [dict(item, _site_token="ab" * 32)])["preview"]
        self.assertEqual(apply_status_sync(plan, preview, config_dir=config)["applied"], 1)
        with ReadOnlyRepository(catalog) as repo:
            marker = json.loads(repo.get_entity("run")["metadata_json"])[STATUS_SYNC_OBSERVATION]
        self.assertEqual((marker["finished_at"], marker["substate"], marker["machine"], marker["site_host"],
                          marker["_site_token"]), (finished, 91, "aurora", "person@aurora.alcf.anl.gov", "ab" * 32))

    def test_allocation_exit_cannot_overwrite_an_interrupted_worker(self):
        target = dict(self.target, target_kind="pool", pool_path="/work/run/pool.db")
        case = dict(pool_path=target["pool_path"], case_id="a", run_dir="/work/run/a", status="INTERRUPTED",
                    observed_at=self.job["observed_at"], job_id="716_3")
        groups = [[("a", ("pool", "run", "/work/run", target["pool_path"], "a", "/work/run/a", None, None))]]
        result = attach_submissions(dict(observations=[case], checked=1), self.receipts, "slurm", [target],
                                    lambda ids: {"716_3": self.job}, machine="perlmutter")
        saved = reconcile_targets("perlmutter", "slurm", "study", groups, [target], self.receipts,
                                  result, SCHEMA, "refresh", [])
        self.assertEqual(saved["observations"], [case])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT job_state FROM job_observations").fetchall(), [("COMPLETED",)])
