"""PBS pool discovery using a disposable catalog and a legacy input-path worker."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from dlite.core.project_metadata import STATUS_SYNC_OBSERVATION
from dlite.core.repository import LiteRepository
from dlite.core.user_config import save_user_index
from dlite.menubar.status_sync_plan import resolve_plan
from dlite.menubar.status_sync_remote import collect_status


class PoolDiscoveryPlanTests(unittest.TestCase):
    root = "/grand/project/scan"
    directory = root + "/psiN_0p100/alpha_0p6"
    deck = "psiN_0p100/alpha_0p6/input.toml"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name)
        db = self.config / "catalog.sqlite"
        self.repo = LiteRepository(db)
        self.addCleanup(self.repo.close)
        save_user_index({"schema_version": 1, "projects": [{"uid": "study", "database": str(db)}]}, self.config)
        self.repo.upsert_entity(uid="study", type="project", name="Study")
        self.add("pool", self.root, kind="pool")
        self.add("run", self.directory, case_id="case-a", input_path=self.deck)
        self.repo.add_relation(source_uid="run", relation_type="member_of", target_uid="pool")

    def add(self, uid, path, kind="simulation", **info):
        self.repo.upsert_entity(uid=uid, type=kind, path=path, name=uid, status="pending",
                                metadata={"machine": "polaris", **info})
        self.repo.add_relation(source_uid=uid, relation_type="member_of", target_uid="study")

    def plan(self, *uids):
        return resolve_plan("study", self.config, run_uids=frozenset(uids), machine="polaris")

    def test_missing_database_requires_unique_root_and_exact_case_deck(self):
        pool, = self.plan("run").pools
        self.assertEqual((pool.path, pool.marker_uid, pool.cases[0].input_path),
                         (self.root + "/pool.db", "pool", self.deck))
        with self.repo.conn:
            self.repo.conn.execute("UPDATE entity SET path=? WHERE uid='run'", (self.directory + "_other",))
        self.assertFalse(self.plan("run").parts())
        with self.repo.conn:
            self.repo.conn.execute("UPDATE entity SET path=? WHERE uid='run'", (self.directory,))
        self.add("other-pool", self.root, kind="pool")
        self.assertFalse(self.plan("run").parts())

    def test_database_conflict_cannot_fall_back_to_standalone_discovery(self):
        self.repo.add_artifact(entity_uid="pool", kind="pool_db", path=self.root + "/one.db")
        self.repo.add_artifact(entity_uid="pool", kind="pool_db", path=self.root + "/two.db")
        self.assertFalse(self.plan("run").parts())

    def test_discover_only_standalone_directories_without_conflicting_jobs(self):
        self.add("single", "/grand/single")
        self.add("deck", "/grand/deck/input.toml", stdout_log="run.log")
        self.add("ambiguous", "/grand/ambiguous", job_id="1.pbs", **{STATUS_SYNC_OBSERVATION: {
            "local_status": "pending", "run_dir": "/grand/ambiguous", "source": "folders",
            "evidence_kind": "pbs_workdir", "job_id": "2.pbs",
        }})
        plan = self.plan("single", "deck", "ambiguous")
        self.assertEqual([(c.uid, c.standalone) for c in plan.folders], [("deck", False), ("single", True)])
        self.assertEqual(plan.skipped, 1)


class LegacyPoolReaderTests(unittest.TestCase):
    claimed = "2026-01-01T10:00:00Z"
    finished = "2026-01-01T11:00:00Z"
    job = "8075317.polaris-pbs-01.example"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "pool.db"
        self.case = {"case_id": "case-a", "input_path": "psi/alpha/input.toml"}
        self.pool = {"path": str(self.db), "marker_uid": "scan", "machine": "polaris",
                     "project_uid": "study", "cases": [{**self.case, "run_dir": str(self.root / "psi/alpha")}]}
        self.marker = {"machine": "polaris", "project_uid": "study", "pool_root": str(self.root),
                       "pool_db": "pool.db"}
        self.manifest = {"machine": "polaris", "project_uid": "study", "run_root": str(self.root),
                         "pool_uid": "scan", "cases": [self.case]}
        self.write("datamak_pool.json", self.marker)
        self.write("pool_manifest.json", self.manifest)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""CREATE TABLE runs (
                id INTEGER PRIMARY KEY, case_id TEXT, input_path TEXT, output_path TEXT, status TEXT,
                worker_id INTEGER, claimed_at TEXT, started_at TEXT, finished_at TEXT, exit_code INTEGER,
                stdout_log TEXT, stderr_log TEXT, restart_path TEXT)""")
            conn.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, run_id INTEGER, event TEXT, "
                         "worker_id INTEGER, created_at TEXT)")
            conn.execute("INSERT INTO runs VALUES (1, 'case-a', 'psi/alpha/input.toml', 'psi/alpha/output', "
                         "'RUNNING', 1, ?, ?, NULL, NULL, NULL, NULL, NULL)", (self.claimed, self.claimed))
            conn.execute("INSERT INTO events VALUES (1, 1, 'CLAIM', 1, ?)", (self.claimed,))
        self.log = self.segment(self.job)

    def write(self, name, data):
        (self.root / name).write_text(json.dumps(data))

    def segment(self, job):
        log = self.root / "psi/alpha/output" / ("job_" + job.split(".")[0] + "_here") / "run.log"
        log.parent.mkdir(parents=True)
        log.write_text(f"pbs_job_id={job} hostfile=worker-01\n")
        return log

    def collect(self, running=True, **options):
        def pbs(jobs):
            self.assertEqual(jobs, [self.job])
            return {"observations": [{"job_id": self.job, "job_state": "R", "status": "RUNNING"}]
                    if running else []}
        return collect_status([{**self.pool, **options}], pbs_reader=pbs)

    def test_normal_refresh_never_scans_legacy_outputs_or_reads_logs(self):
        with patch("dlite.menubar.status_sync_remote._legacy_pbs_segment",
                   side_effect=AssertionError("Unexpected output lookup")):
            for options in ({}, {"recover": False}, {"recover": True, "required_count": 0}):
                with self.subTest(options=options):
                    result = self.collect(**options)
                    self.assertEqual((result["checked"], result["skipped"]), (1, 1))
                    self.assertIsNone(result["reported_active"][0]["job_id"])

    def test_recovery_only_inspects_the_selected_prefix_even_if_a_case_is_missing(self):
        cases = [{"case_id": "missing"}, *self.pool["cases"]]
        with patch("dlite.menubar.status_sync_remote._legacy_pbs_segment",
                   side_effect=AssertionError("Unexpected unselected output lookup")):
            result = self.collect(cases=cases, recover=True, required_count=1)
        self.assertEqual(result["pool_counts"], [2])
        self.assertEqual(result["reported_active"][0]["case_id"], "case-a")
        self.assertIsNone(result["reported_active"][0]["job_id"])
        reversed_cases = self.collect(cases=cases[::-1], recover=True, required_count=1)
        self.assertEqual(reversed_cases["observations"][0]["job_id"], self.job)
        self.assertEqual(reversed_cases["checked"], 2)

    def test_active_segment_needs_current_worker_header_and_pbs_confirmation(self):
        previous = self.segment("4.example")
        os.utime(previous, (100, 100))
        before = self.db.read_bytes()
        row, = self.collect(recover=True)["observations"]
        self.assertEqual((row["job_id"], row["job_state"]), (self.job, "RUNNING"))
        self.assertFalse(self.collect(running=False, recover=True)["observations"])
        self.assertEqual(self.db.read_bytes(), before)
        self.segment("5.example")
        self.assertIsNone(self.collect(recover=True)["reported_active"][0]["job_id"])

    def test_stale_log_wrong_worker_and_new_claim_cannot_identify_a_job(self):
        self.log.write_text(f"pbs_job_id={self.job} hostfile=worker-02\n")
        self.assertFalse(self.collect(recover=True)["observations"])
        self.log.write_text(f"pbs_job_id={self.job} hostfile=worker-01\n")
        os.utime(self.log, (100, 100))
        self.assertFalse(self.collect(recover=True)["observations"])
        os.utime(self.log)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO events VALUES (2, 1, 'CLAIM', 2, ?)", (self.finished,))
        self.assertFalse(self.collect(recover=True)["observations"])

    def test_finished_case_only_uses_recorded_segment_and_its_checkpoint(self):
        previous = self.segment("4.example")
        # A launcher's absolute restart path and the catalog can name the
        # same filesystem through different mount points.
        alias = self.root / "grand"
        alias.symlink_to(self.root / "psi")
        checkpoint = alias / self.log.parent.relative_to(self.root / "psi") / "output/run.checkpoint.421.bp"
        checkpoint.mkdir(parents=True)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            log = str(self.log.relative_to(self.root))
            conn.execute("UPDATE runs SET status='INTERRUPTED', finished_at=?, exit_code=0, stdout_log=?, "
                         "stderr_log=?, restart_path=?", (self.finished, log, log, str(checkpoint)))
            conn.execute("INSERT INTO events VALUES (2, 1, 'FINISH', 1, ?)", (self.finished,))
        self.assertNotIn("checkpoint_path", self.collect(recover=True)["observations"][0])
        (checkpoint / "md.idx").touch()
        with patch("dlite.menubar.status_sync_remote._segment_checkpoint",
                   side_effect=AssertionError("Unexpected checkpoint file lookup")):
            row, = self.collect()["observations"]
        self.assertEqual(row["status"], "INTERRUPTED")
        self.assertIsNone(row["job_id"])
        self.assertNotIn("checkpoint_path", row)
        row, = self.collect(recover=True)["observations"]
        self.assertEqual((row["job_id"], row["checkpoint_path"], row["saved_step"]),
                         (self.job, str(checkpoint), 421))
        old = previous.parent / "output/run.checkpoint.11.bp"
        old.mkdir(parents=True)
        (old / "md.idx").touch()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE runs SET restart_path=?", (str(old),))
        self.assertNotIn("checkpoint_path", self.collect(recover=True)["observations"][0])

    def test_manifest_cannot_override_contradictions_or_duplicate_cases(self):
        marker = {**self.marker, "pool_uid": "scan"}
        marker.pop("machine")
        self.write("datamak_pool.json", marker)
        self.assertFalse(self.collect(recover=True)["observations"])
        for key in ("pool_uid", "machine", "project_uid", "pool_root", "pool_db"):
            self.write("datamak_pool.json", {**self.marker, key: "wrong"})
            self.assertFalse(self.collect(recover=True)["observations"], key)
        self.write("datamak_pool.json", self.marker)
        for change in ({"pool_uid": "other"}, {"cases": [self.case, self.case]},
                       {"cases": [{**self.case, "input_path": "psi/other/input.toml"}]}):
            self.write("pool_manifest.json", {**self.manifest, **change})
            self.assertFalse(self.collect(recover=True)["observations"], change)

    def test_legacy_import_packet_can_confirm_missing_manifest(self):
        (self.root / "pool_manifest.json").unlink()
        self.assertFalse(self.collect(recover=True)["observations"])
        self.write("datamak_lite.json", {"root_uid": "scan", "entities": [
            {"type": "pool", "uid": "scan", "path": str(self.root),
             "metadata": {"project_uid": "study", "machine": "polaris"}},
            {"type": "simulation", "metadata": self.case},
        ]})
        self.assertEqual(len(self.collect(recover=True)["observations"]), 1)
