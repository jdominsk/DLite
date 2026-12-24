"""Local-only launch cache and review suggestions for PBS and Slurm."""

from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from dlite.core.hpc_history import (catalog_index, history_cursor, history_due, history_rows,
                                    history_store, list_folders, review_folders, save_history, selected_folders)
from dlite.core.repository import LiteRepository
from dlite.core.user_config import save_user_index


class HistoryCacheTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name).resolve()
        self.cache = self.config / "folder_history.sqlite"
        self.project = self.config / "project.sqlite"
        save_user_index({"schema_version": 1, "projects": [{"uid": "p", "database": str(self.project)}]},
                        self.config)
        self.pbs = dict(owner="alice", job_id="10.pbs", state="R", source="pbs_workdir", path="/grand/a",
                        submitted_at="2026-01-01T01:00:00Z", started_at="2026-01-01T01:10:00Z")
        self.slurm = dict(self.pbs, job_id="20_1", source="slurm_workdir", state="RUNNING",
                          cluster="perlmutter", path="/pscratch/a")

    def save(self, machine, *jobs, day=2, **kwargs):
        inventory = dict(machine=machine, owner="alice", jobs=list(jobs), complete=True,
                         checked_at=f"2026-01-{day:02}T00:00:00Z")
        save_history(self.config, {**inventory, **kwargs})

    def test_empty_badge_and_cursor_do_not_create_a_cache(self):
        result = list_folders(self.config)
        self.assertCountEqual(result["machines"], ["polaris", "aurora", "perlmutter"])
        for field in ("sources", "jobs", "folders", "projects"):
            self.assertEqual(result[field], [])
        self.assertIsNone(history_cursor(self.config, "aurora"))
        self.assertTrue(history_due(self.config, "perlmutter"))
        self.assertFalse(self.cache.exists())

    def test_legacy_cache_reads_before_first_write_and_keeps_decisions_on_migration(self):
        with closing(sqlite3.connect(self.cache)) as db, db:
            db.executescript("""
                CREATE TABLE history_source(machine TEXT PRIMARY KEY, owner, checked_at, complete_at, message);
                CREATE TABLE hpc_jobs(id INTEGER PRIMARY KEY, machine,owner,job_id,submitted_at,started_at,job_name,
                  path,source,receipt_uid,receipt_kind,project_uid, UNIQUE(machine,owner,job_id,submitted_at));
                CREATE TABLE job_states(job INTEGER REFERENCES hpc_jobs(id), checked_at, state, ended_at,
                  PRIMARY KEY(job, checked_at));
                CREATE TABLE folder_review(id INTEGER PRIMARY KEY,machine,owner,path,state DEFAULT 'new',token,preview,
                  UNIQUE(machine,owner,path));
                INSERT INTO history_source VALUES('polaris','alice','2026-01-02T00:00:00Z',NULL,'');
                INSERT INTO hpc_jobs VALUES(22,'polaris','alice','10.pbs','2026-01-01T01:00:00Z',
                  '2026-01-01T01:10:00Z',NULL,'/grand/a','pbs_workdir',NULL,NULL,NULL);
                INSERT INTO job_states VALUES(22,'2026-01-02T00:00:00Z','R',NULL);
                INSERT INTO folder_review VALUES(7,'polaris','alice','/lus/grand/projects/a','later',NULL,NULL);
            """)
        original = self.cache.read_bytes()
        result = list_folders(self.config)
        self.assertEqual(result["jobs"][0]["id"], "22")
        self.assertEqual(self.cache.read_bytes(), original)
        with self.assertRaises(ValueError):
            self.save("polaris", dict(self.pbs, owner="wrong"))
        with history_store(self.config) as db:
            self.assertNotIn("sluid", [r["name"] for r in db.execute("PRAGMA table_info(hpc_jobs)")])
        later = dict(self.pbs, started_at="2026-01-01T03:10:00Z")
        self.save("polaris", self.pbs, later, day=3)
        self.save("polaris", self.pbs, later, day=4)
        self.save("perlmutter", self.slurm)
        with history_store(self.config) as db:
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(len(history_rows(db)), 3)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM job_states").fetchone()[0], 3)
        folder, = selected_folders(self.config, ["7"])
        self.assertEqual(folder["state"], "later")
        self.assertEqual(len(folder["job_ids"]), 2)

    def test_sites_and_owners_isolate_review_and_history(self):
        self.save("polaris", self.pbs)
        self.save("aurora", self.pbs)
        self.save("perlmutter", dict(self.slurm, path=self.pbs["path"]))
        rows = list_folders(self.config)
        self.assertEqual(len(rows["sources"]), 3)
        self.assertEqual(len(rows["folders"]), 3)
        self.assertEqual(len({j["id"] for j in rows["jobs"]}), 3)
        fid = next(f["id"] for f in rows["folders"] if f["machine"] == "aurora")
        after = review_folders(self.config, [fid], "ignore")
        self.assertCountEqual([f["machine"] for f in after["folders"]], ["polaris", "perlmutter"])
        self.save("aurora", dict(self.pbs, owner="bob"), day=3, owner="bob")
        current = list_folders(self.config)
        self.assertEqual({f["owner"] for f in current["folders"] if f["machine"] == "aurora"}, {"bob"})
        with self.assertRaises(ValueError):
            selected_folders(self.config, [fid])
        self.save("aurora", self.pbs, day=4)
        self.assertEqual(after["folders"], list_folders(self.config)["folders"])

    def test_partial_responses_keep_cursor_and_failed_write_rolls_back(self):
        self.save("perlmutter", self.slurm)
        before = history_cursor(self.config, "perlmutter")
        self.assertEqual(before, dict(owner="alice", complete_at="2026-01-02T00:00:00Z"))
        self.assertIsNone(history_cursor(self.config, "aurora"))
        complete = dict(self.slurm, state="COMPLETED", ended_at="2026-01-02T02:10:00Z")
        self.save("perlmutter", complete, day=3, complete=False)
        self.save("perlmutter", self.slurm, day=2)
        self.assertEqual(history_cursor(self.config, "perlmutter"), before)
        with self.assertRaises(ValueError):
            self.save("perlmutter", dict(self.slurm, job_id="37"), dict(self.slurm, owner="bob"), day=4)
        current = list_folders(self.config)
        self.assertIn("incomplete", current["sources"][0]["message"])
        self.assertEqual([j["state"] for j in current["jobs"]], ["COMPLETED"])
        self.save("perlmutter", day=5, complete=False, owner="bob")
        self.assertIsNone(history_cursor(self.config, "perlmutter"))

    def test_slurm_starts_reused_numbers_and_optional_sluid(self):
        self.save("perlmutter", self.slurm)
        rows = [dict(self.slurm, sluid="first"), dict(self.slurm, sluid="second"),
                dict(self.slurm, started_at="2026-01-01T02:00:00Z"),
                dict(self.slurm, submitted_at="2026-01-01T03:00:00Z", started_at="2026-01-01T03:01:00Z")]
        self.save("perlmutter", *rows, day=3)
        saved = list_folders(self.config)
        self.save("perlmutter", *rows, day=4)
        self.assertEqual(saved["jobs"], list_folders(self.config)["jobs"])
        with history_store(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM job_states").fetchone()[0], 4)
            self.assertCountEqual([row["sluid"] for row in history_rows(db)], ["first", "second", "", ""])
        self.save("perlmutter", self.slurm, day=5)
        self.assertEqual(history_cursor(self.config, "perlmutter")["complete_at"], "2026-01-04T00:00:00Z")

    def test_bad_launch_rows_do_not_advance_incremental_lookup(self):
        bad = [dict(self.slurm, **fields) for fields in (
            {"state": "PENDING"}, {"job_id": "44.batch"}, {"job_id": "45.1"}, {"job_id": "97.pbs"},
            {"started_at": None}, {"started_at": "2025-01-01T01:00:00Z"}, {"ended_at": "wrong"},
            {"cluster": None}, {"cluster": "other"})]
        self.save("perlmutter", *bad, dict(self.slurm, source="pbs_workdir"))
        self.assertIsNone(history_cursor(self.config, "perlmutter"))
        jobs = list_folders(self.config)
        self.assertEqual(len(jobs["jobs"]), 1)
        self.assertIsNone(jobs["jobs"][0]["path"])
        self.assertEqual(jobs["folders"], [])

    def test_exact_home_software_interactive_and_shared_paths_stay_in_history(self):
        with LiteRepository(self.project) as repo:
            repo.upsert_entity(uid="p", type="project", name="Project")
            details = dict(target_machine="perlmutter", machine="WEST", target_pool_root="/pscratch/pool",
                           target_run_directory="/pscratch/case", job_id="50", executable_path="/global/software/code")
            repo.upsert_entity(uid="one", type="simulation", name="First", path="/pscratch/one", metadata=details)
            repo.upsert_entity(uid="two", type="simulation", name="Second", path="/pscratch/two",
                               metadata=dict(machine="perlmutter", job_id="50"))
            repo.upsert_entity(uid="elsewhere", type="pool", name="Other", path="/pscratch/other",
                               metadata=dict(machine="perlmutter", ssh_host="bob@perlmutter"))
            repo.upsert_entity(uid="unrelated", type="pool", name="Other site", path="/pscratch/separate",
                               metadata=dict(machine="polaris"))
        paths = ["/pscratch/shared", "/pscratch/pool", "/pscratch/case", "/home/alice", "/global/homes/a/alice",
                 "/global/software", "/pscratch/misc", "/pscratch/other", "/pscratch/separate", "/home/alice/run"]
        jobs = [dict(self.slurm, job_id=str(50 + i), path=path, job_name="interactive" if i == 6 else "run")
                for i, path in enumerate(paths)]
        original = self.project.read_bytes()
        self.save("perlmutter", *jobs, home_paths=["/home/alice", "/global/homes/a/alice"])
        self.save("perlmutter", *jobs, day=3)
        result = list_folders(self.config)
        self.assertCountEqual([r["path"] for r in result["jobs"]], paths)
        self.assertCountEqual([r["path"] for r in result["folders"]], paths[-3:])
        _, roots, _, by_uid = catalog_index(self.config, machine="perlmutter", owner="alice")
        self.assertNotIn("/pscratch/other", roots)
        self.assertIn(("p", None), by_uid["elsewhere"])
        self.assertIn(("p", None), by_uid["unrelated"])
        self.assertEqual(original, self.project.read_bytes())
