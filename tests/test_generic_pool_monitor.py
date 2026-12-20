"""Code-independent monitoring using disposable catalogs and remote pool fixtures."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from dlite.core.repository import LiteRepository
from dlite.core.user_config import save_user_index
from dlite.menubar.status_sync_plan import resolve_plan
from dlite.menubar.status_sync_remote import collect_status


class GenericMonitorPlanTests(unittest.TestCase):
    root = "/pscratch/sd/u/user/pool"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name)
        self.db = self.config / "catalog.sqlite"
        save_user_index({"schema_version": 1, "projects": [{"uid": "study", "database": str(self.db)}]},
                        self.config)
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="study", type="project", name="Research")
            repo.upsert_entity(uid="pool", type="pool", name="Run 29", path=self.root,
                               metadata={"code": "AGIK-GK", "pool_db": "pool.db"})
            repo.upsert_entity(uid="run", type="simulation", name="Run", status="prepared",
                               path=f"{self.root}/cases/replay",
                               metadata={"case_id": "replay", "input_path": "cases/replay/input.toml"})
            for uid, parent in (("pool", "study"), ("run", "study"), ("run", "pool")):
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=parent)

    def test_prepared_run_matches_registered_pool_without_solver_or_project_name_gate(self):
        before = self.db.read_bytes()
        pool, = resolve_plan("study", self.config).pools
        case, = pool.cases
        self.assertEqual((pool.path, pool.marker_uid), (f"{self.root}/pool.db", None))
        self.assertEqual((case.uid, case.case_id, case.run_dir, case.input_path),
                         ("run", "replay", f"{self.root}/cases/replay", "cases/replay/input.toml"))
        self.assertEqual(self.db.read_bytes(), before)

    def test_marker_lookup_only_for_missing_database_and_canonical_case(self):
        with LiteRepository(self.db) as repo, repo.conn as conn:
            conn.execute("UPDATE entity SET metadata_json='{}' WHERE uid='pool'")
        pool, = resolve_plan("study", self.config).pools
        self.assertEqual((pool.path, pool.marker_uid), (f"{self.root}/pool.db", "pool"))
        with LiteRepository(self.db) as repo, repo.conn as conn:
            conn.execute("UPDATE entity SET metadata_json=? WHERE uid='pool'",
                         (json.dumps({"pool_db": "pool.db", "pool_database": "other.db"}),))
        self.assertFalse(resolve_plan("study", self.config).pools)
        with LiteRepository(self.db) as repo, repo.conn as conn:
            conn.execute("UPDATE entity SET metadata_json='{}' WHERE uid='pool'")
            conn.execute("UPDATE entity SET path=? WHERE uid='run'", (f"{self.root}/cases/other",))
        self.assertFalse(resolve_plan("study", self.config).pools)

    def test_prepared_standalone_and_pbs_use_current_identifiers(self):
        with LiteRepository(self.db) as repo:
            for uid, machine, job in (("ion", "perlmutter", "114"), ("electron", "polaris", "211.pbs")):
                repo.upsert_entity(uid=uid, type="simulation", name=uid, status="Prepared", path="/scratch/" + uid,
                                   metadata={"machine": machine, "job_id": job, "code": "custom"})
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid="study")
        folders = resolve_plan("study", self.config, source="folders").folders
        self.assertIn(("ion", "114"), [(c.uid, c.job_id) for c in folders])
        pbs = resolve_plan("study", self.config, source="polaris").pbs_jobs
        self.assertEqual([("electron", "211.pbs")], [(c.uid, c.job_id) for c in pbs])


class WorkerPoolTests(unittest.TestCase):
    start = "2026-12-20T07:00:00Z"
    end = "2026-12-20T08:00:00Z"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "pool.db"
        self.case = {"case_id": "replay", "run_dir": str(self.root / "cases/replay"),
                     "input_path": "cases/replay/input.toml"}
        self.pool = {"path": str(self.db), "cases": [self.case]}
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""CREATE TABLE runs (
                id INTEGER PRIMARY KEY, case_id TEXT, input_path TEXT, status TEXT,
                attempt INTEGER, slurm_job_id TEXT, started_at TEXT, finished_at TEXT,
                checkpoint_path TEXT, last_error TEXT, exit_code INTEGER, completed_step INTEGER
            )""")
            conn.execute("""INSERT INTO runs VALUES (
                1,'replay','./cases/replay/input.toml','INTERRUPTED',2,NULL,?,?,
                'cases/replay/attempts/0002/output/replay.restart.15.checkpoint.42.bp',
                'Wall time',0,43)""", (self.start, self.end))

    def change(self, sql):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(sql)

    def test_attempt_and_checkpoint_metadata_are_distinct_from_latest_progress(self):
        before = self.db.read_bytes()
        row, = collect_status([self.pool])["observations"]
        self.assertEqual((row["attempt_id"], row["started_at"], row["finished_at"], row["status_at"]),
                         (2, self.start, self.end, self.end))
        self.assertEqual((row["exit_code"], row["stop_reason"], row["saved_step"], row["completed_step"]),
                         (0, "Wall time", 42, 43))
        self.assertTrue(row["checkpoint_path"].endswith(".checkpoint.42.bp"))
        self.assertEqual(self.db.read_bytes(), before)
        self.change("UPDATE runs SET attempt=3")
        retry, = collect_status([self.pool])["observations"]
        self.assertNotIn("checkpoint_path", retry)
        self.assertNotIn("saved_step", retry)

    def test_worker_only_claim_reported_separately_until_scheduler_confirmation(self):
        self.change("UPDATE runs SET status='RUNNING', finished_at=NULL, exit_code=NULL, attempt=3")
        result = collect_status([self.pool])
        self.assertEqual((result["checked"], result["skipped"], result["observations"]), (1, 1, []))
        report, = result["reported_active"]
        self.assertEqual((report["case_id"], report["status_at"], report["attempt_id"]), ("replay", self.start, 3))
        self.assertNotIn("checkpoint_path", report)
        self.change("UPDATE runs SET slurm_job_id='42'")
        with patch("dlite.menubar.status_sync_remote.active_job_states", return_value={"42": "RUNNING"}):
            result = collect_status([self.pool])
        self.assertEqual((result["skipped"], result["reported_active"]), (0, []))
        self.assertEqual(result["observations"][0]["job_id"], "42")

    def test_marker_must_confirm_registered_pool(self):
        self.pool.update(marker_uid="pool", project_uid="study")
        marker = self.root / "datamak_pool.json"
        self.assertFalse(collect_status([self.pool])["observations"])
        fields = {"pool_uid": "pool", "project_uid": "study", "pool_root": str(self.root), "pool_db": "pool.db"}
        for key in fields:
            with self.subTest(key=key):
                marker.write_text(json.dumps({**fields, key: "other"}))
                self.assertFalse(collect_status([self.pool])["observations"])
        marker.write_text(json.dumps(fields))
        self.assertEqual(len(collect_status([self.pool])["observations"]), 1)

    def test_deck_directory_and_id_must_agree_and_match_a_unique_row(self):
        for key in self.case:
            with self.subTest(key=key):
                pool = {**self.pool, "cases": [{**self.case, key: "other"}]}
                self.assertFalse(collect_status([pool])["observations"])
        self.change("INSERT INTO runs(case_id,input_path,status) VALUES('replay','cases/other/input.toml','DONE')")
        self.assertFalse(collect_status([self.pool])["observations"])
