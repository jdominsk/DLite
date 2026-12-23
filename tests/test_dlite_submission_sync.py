"""Exercise the rendered login-host reader, local preview and catalog write together."""

from contextlib import closing, contextmanager, redirect_stdout
from dataclasses import astuple
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dlite.core.job_preparation import prepare_job
from dlite.core.repository import LiteRepository, ReadOnlyRepository
from dlite.core.user_config import save_user_index
from dlite.menubar.snapshot import STATUS_SYNC_OBSERVATION, simulation_details
from dlite.menubar.status_sync import check, run
from dlite.menubar.status_sync_apply import apply_status_sync
from dlite.menubar.status_sync_plan import resolve_plan
from dlite.tools import dlite_submit


class SubmissionSyncTests(unittest.TestCase):
    job = "71001.pbs-01.cluster.example"
    child = "71002.pbs-01.cluster.example"

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.config, self.db, self.root = home / "config", home / "catalog.sqlite", home / "work"
        self.root.mkdir()
        # The test login host and catalog share a temporary filesystem.
        for change in (patch.dict(os.environ, DLITE_HOME=str(home / "remote")),
                       patch("dlite.core.run_evidence.LOCAL_PATH_PREFIXES", ())):
            change.start()
            self.addCleanup(change.stop)
        save_user_index({"schema_version": 1, "projects": [{"uid": "study", "database": str(self.db)}]},
                        self.config)
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.submitted = (self.now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.jobs = {}
        self.scheduler_calls = []
        self.started = (self.now - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def register(self, *, pool=False, machine="aurora", active=None):
        self.machine = machine
        self.target = ("pool", "pool") if pool else ("run", "simulation")
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="study", type="project", name="Sample project")
            info = {"machine": machine, "code": "Solver"}
            if pool:
                repo.upsert_entity(uid="pool", type="pool", name="Pool", path=str(self.root), metadata=info)
                repo.add_artifact(entity_uid="pool", kind="pool_database", path=str(self.root / "pool.db"))
                repo.add_relation(source_uid="pool", relation_type="member_of", target_uid="study")
                with closing(sqlite3.connect(self.root / "pool.db")) as conn, conn:
                    conn.execute("CREATE TABLE runs(case_id, input_path, status, pbs_job_id, started_at)")
                    conn.execute("INSERT INTO runs VALUES ('a', 'a/input.toml', ?, ?, ?)",
                                 ("RUNNING" if active else "PENDING", active,
                                  self.started if active else None))
            repo.upsert_entity(uid="run", type="simulation", name="Case", status="PENDING" if pool else "PREPARED",
                               path=str(self.root / "a" if pool else self.root),
                               metadata={**info, "case_id": "a"} if pool else info)
            repo.add_relation(source_uid="run", relation_type="member_of", target_uid="study")
            if pool:
                repo.add_relation(source_uid="run", relation_type="member_of", target_uid="pool")
            with repo.conn:
                repo.conn.execute("UPDATE entity SET updated_at = ?",
                                  ((self.now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),))

    def receipt(self, job, state, *, dependency=None, project="study"):
        scheduler = "slurm" if self.machine == "perlmutter" else "pbs"
        dlite_submit.record((self.machine, scheduler, project, *self.target, str(self.root),
                             job, self.submitted, dependency, 6, "01:00:00"))
        self.jobs[job] = state

    def command(self, args, **kwargs):
        # Execute exactly what read_remote would stream. All nested commands
        # reach this same mock, so no SSH or scheduler client is invoked.
        if args[0] == "/usr/bin/ssh":
            with redirect_stdout(StringIO()) as output:
                exec(compile(kwargs["input"], "<remote-reader>", "exec"), {})
            return SimpleNamespace(returncode=0, stdout=output.getvalue())
        if args[0] == "qstat":
            ids = self.jobs.keys() & set(args)
            self.assertNotIn("-x", args)
            self.scheduler_calls.append(ids)
            jobs = {job: {"job_state": self.jobs[job]} for job in ids}
            return SimpleNamespace(returncode=0, stdout=json.dumps({"Jobs": jobs}).encode())
        if args[0] == "squeue":
            ids = next(arg for arg in args if arg.startswith("--jobs="))[7:].split(",")
            self.scheduler_calls.append(set(ids))
            lines = [f"{job}|{self.jobs[job]}|{self.submitted[:-1]}|N/A|{self.root}" for job in ids]
            return SimpleNamespace(returncode=0, stdout="\n".join(lines))
        self.fail(f"Unexpected command {args}")

    def preview(self):
        plan = resolve_plan("study", self.config, run_uid="run", machine=self.machine)
        with (patch("dlite.menubar.status_sync.connection_options", return_value=()),
              patch("dlite.menubar.status_sync.subprocess.run", side_effect=self.command)):
            result = check(plan)
        self.assertIn("preview", result, result)
        return plan, result["preview"]

    def verify_sync(self, job, status="PENDING"):
        plan, preview = self.preview()
        self.assertIsNotNone(preview)
        self.assertEqual(len(preview["records"]), 1)
        evidence = preview["records"][0]["observation"]
        self.assertEqual((job, status), (evidence["job_id"], evidence["status"]))
        saved = apply_status_sync(plan, preview, config_dir=self.config)
        self.assertEqual(saved["recorded"], 1)
        with ReadOnlyRepository(self.db) as repo:
            row = repo.get_entity("run")
            metadata = json.loads(row["metadata_json"])
            details = simulation_details(repo, row, metadata)
        self.assertEqual((job, status), (details["job_id"], row["status"]))
        if self.child in self.jobs:
            self.assertEqual(details["dependent_job_ids"], [self.child])
        self.assertEqual(evidence["submitted_at"], self.submitted)
        self.assertEqual(metadata[STATUS_SYNC_OBSERVATION]["submitted_at"], self.submitted)
        if status == "PENDING":
            self.assertEqual((details["activity_source"], details["activity_at"]), ("Submission", self.submitted))
        else:
            self.assertEqual(metadata[STATUS_SYNC_OBSERVATION]["case_id"], "a")
            self.assertEqual((details["activity_source"], details["activity_at"]), ("Start of attempt", self.started))

    def polaris(self, action, state=None, *, selection=False, prepared_only=False, source="polaris", run_uid="run",
                recover=False):
        """Run the actual streamed login program against a disposable site."""
        def command(args, **kwargs):
            if args[0] == "/usr/bin/ssh":
                return self.command(args, **kwargs)
            if not state:
                self.fail(f"Sync must use only the remote database, got {args}")
            if args[0] == "qselect":
                self.scheduler_calls.append("qselect")
                return SimpleNamespace(returncode=0, stdout=self.job.encode())
            if args[0] == "qstat":
                self.scheduler_calls.append("qstat")
                job = {"Job_Owner": "user@login", "Submit_Host": "login", "Job_Name": "example",
                       "Output_Path": f"login:{self.root}/example.o71001",
                       "Error_Path": f"login:{self.root}/example.e71001",
                       "job_state": state, "ctime": int(self.now.timestamp()) - 3600,
                       "stime": int(self.now.timestamp()) - 1000, "obittime": int(self.now.timestamp()) - 300,
                       "Exit_status": 0}
                jobs = {self.job: job} if self.job in args else {}
                return SimpleNamespace(returncode=0, stdout=json.dumps({"Jobs": jobs}).encode())
            self.fail(f"Unexpected command {args}")

        payload = {"database_path": str(self.db), "machine": self.machine, "run_uids": [run_uid]}
        if prepared_only:
            payload.update(run_uids=[], prepared_only=True)
        with (patch("dlite.menubar.status_sync.connection_options", return_value=()),
              patch("dlite.menubar.status_sync.subprocess.run", side_effect=command),
              patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name="user")),
              patch("sys.stdin", StringIO(json.dumps(payload)))):
            return run(SimpleNamespace(project_uid="study", config_dir=self.config, action=action,
                                       source="selection" if selection else source, recover_folders=recover))

    def prepare(self, uid, kind):
        def register_site(job):
            return dlite_submit.prepare_target(astuple(job)[:-1], job.prepared_at)
        return prepare_job(self.db, "study", uid, kind, register_site)

    @contextmanager
    def forbid_worker_access(self, directory):
        def guard(operation):
            def checked(path, *args, **kwargs):
                self.assertNotIn(str(directory), str(path))
                return operation(path, *args, **kwargs)
            return checked
        with (patch("sqlite3.connect", guard(sqlite3.connect)), patch("os.stat", guard(os.stat)),
              patch("os.scandir", guard(os.scandir))):
            yield

    def test_filtered_pool_refresh_checks_whole_selected_pool_and_imports_other_pool_from_site_only(self):
        self.register(machine="polaris", pool=True, active=self.job)
        hidden = self.root.parent / "hidden"
        hidden.mkdir()
        finished = (self.now - timedelta(minutes=5)).isoformat()
        with closing(sqlite3.connect(self.root / "pool.db")) as db, db:
            db.execute("ALTER TABLE runs ADD COLUMN finished_at")
            db.execute("INSERT INTO runs(case_id,input_path,status) VALUES ('b','b/input.toml','PENDING')")
        with closing(sqlite3.connect(hidden / "pool.db")) as db, db:
            db.execute("CREATE TABLE runs(case_id, input_path, status, started_at, finished_at)")
            db.execute("INSERT INTO runs VALUES ('c','c/input.toml','SUCCESS',?,?)", (self.started, finished))
        with LiteRepository(self.db) as repo:
            for uid, site, directory in (("hidden", "polaris", hidden), ("elsewhere", "aurora", hidden.parent / "other")):
                repo.upsert_entity(uid=uid, name=uid, type="pool", path=str(directory), metadata={"machine": site})
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid="study")
            repo.add_artifact(entity_uid="hidden", kind="pool_database", path=str(hidden / "pool.db"))
            for uid, parent, directory in (("b", "pool", self.root), ("c", "hidden", hidden)):
                repo.upsert_entity(uid=uid, name=uid, type="simulation", status="PENDING", path=str(directory / uid),
                                   metadata={"machine": "polaris", "case_id": uid})
                for owner in ("study", parent):
                    repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=owner)
            with repo.conn:
                repo.conn.execute("UPDATE entity SET updated_at = ? WHERE uid IN ('b','c')",
                                  ((self.now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),))

        reconciled = self.polaris("reconcile", "R", selection=True, run_uid="c")
        self.assertEqual(reconciled["reconciled"], 1, reconciled)
        for uid in ("pool", "hidden", "elsewhere"):
            self.prepare(uid, "pool")
        with closing(sqlite3.connect(self.root / "pool.db")) as db, db:
            db.execute("UPDATE runs SET status='INTERRUPTED', started_at=?, finished_at=? WHERE case_id='b'",
                       (self.started, finished))
        with closing(sqlite3.connect(hidden / "pool.db")) as db, db:
            db.execute("UPDATE runs SET status='CRASHED'")
        with self.forbid_worker_access(hidden):
            result = self.polaris("refresh-selection", "R", selection=True)
        self.assertEqual(result.get("checked"), 2, result)
        self.assertEqual(result.get("prepared_checked"), 2, result)
        self.assertEqual(result.get("database_imported"), 1, result)
        with ReadOnlyRepository(self.db) as repo:
            self.assertEqual(repo.get_entity("run")["status"], "RUNNING")
            self.assertEqual(repo.get_entity("b")["status"], "INTERRUPTED")
            self.assertEqual(repo.get_entity("c")["status"], "SUCCESS")
            events = [json.loads(row[0]) for row in repo.conn.execute(
                "SELECT metadata_json FROM event WHERE event_type='job_prepared'")]
            self.assertEqual({e["target_uid"] for e in events if e.get("last_check", {}).get("registered")},
                             {"pool", "hidden"})

    def test_prepared_only_uses_site_database_without_checking_workers(self):
        self.register(machine="polaris", pool=True)
        job = self.prepare("pool", "pool")
        dlite_submit.record((*astuple(job)[:-1], self.job, job.prepared_at, None, None, None))
        with self.forbid_worker_access(self.root):
            result = self.polaris("refresh-selection", selection=True, prepared_only=True)
        self.assertEqual(result.get("checked"), 0, result)
        self.assertEqual(result.get("prepared_checked"), 1, result)
        with ReadOnlyRepository(self.db) as repo:
            event = repo.conn.execute("SELECT metadata_json FROM event WHERE event_type='job_prepared'").fetchone()
            self.assertEqual(json.loads(event[0])["last_check"]["job_id"], self.job)
            self.assertEqual(repo.get_entity("run")["status"], "PENDING")

    def test_manual_and_hourly_refresh_skip_registered_logs_until_explicit_recovery(self):
        self.register(machine="perlmutter")
        log = self.root / "run.log"
        log.write_text("AGIK: failed\n")
        with LiteRepository(self.db) as repo, repo.conn as db:
            repo.add_artifact(entity_uid="run", kind="stdout_log", path="run.log")
            db.execute("UPDATE entity SET metadata_json=? WHERE uid='run'",
                       (json.dumps({"machine": "perlmutter", "code": "AGIK"}),))
        with self.forbid_worker_access(self.root):
            manual = self.polaris("refresh-selection", selection=True)
            hourly = self.polaris("poll", source="folders")
        self.assertEqual(manual.get("recorded", 0), 0, manual)
        self.assertEqual(hourly.get("recorded", 0), 0, hourly)
        blocked = self.polaris("poll", source="folders", recover=True)
        self.assertIn("explicit", blocked["message"])
        recovered = self.polaris("refresh-selection", selection=True, recover=True)
        self.assertEqual(recovered.get("recorded"), 1, recovered)
        self.assertEqual(recovered["changes"][0]["status"], "CRASHED")

    def test_hourly_aurora_preparations_without_worker_sources(self):
        self.register(machine="aurora")
        self.prepare("run", "simulation")
        result = self.polaris("poll", source="aurora")
        self.assertEqual(result.get("prepared_checked"), 1, result)
        self.assertEqual(result.get("checked"), 0, result)

    def test_hourly_perlmutter_preparations_without_pool_sources(self):
        self.register(machine="perlmutter")
        self.prepare("run", "simulation")
        result = self.polaris("poll", source="database")
        self.assertEqual(result.get("prepared_checked"), 1, result)
        self.assertEqual(result.get("checked"), 0, result)

    def test_polaris_reconcile_then_pull_without_live_worker_or_scheduler(self):
        self.register(machine="polaris", pool=True, active=self.job)
        case = {"case_id": "a", "input_path": "a/input.toml", "machine": "polaris"}
        with LiteRepository(self.db) as repo, repo.conn as db:
            db.execute("DELETE FROM artifact WHERE kind='pool_database'")
            db.execute("UPDATE entity SET metadata_json=? WHERE uid='run'", (json.dumps(case),))
        (self.root / "datamak_pool.json").write_text(json.dumps({
            "machine": "polaris", "project_uid": "study", "pool_root": str(self.root), "pool_db": "pool.db"}))
        (self.root / "pool_manifest.json").write_text(json.dumps({
            "machine": "polaris", "project_uid": "study", "run_root": str(self.root),
            "pool_uid": "pool", "cases": [case]}))
        site = Path(os.environ["DLITE_HOME"]) / "operations.sqlite"
        before = self.db.read_bytes()
        preview = self.polaris("preview", "R")
        self.assertEqual((preview["recordable"], preview["discovered"]), (1, 1))
        self.assertFalse(site.exists())
        self.assertEqual(before, self.db.read_bytes())
        remote = self.polaris("reconcile", "R")
        self.assertEqual((remote["reconciled"], remote["discovered"]), (1, 1))
        self.assertEqual(before, self.db.read_bytes())
        with closing(sqlite3.connect(site)) as db:
            self.assertEqual(db.execute("SELECT target_uid, job_id FROM submissions").fetchall(), [("pool", self.job)])
            self.assertEqual(db.execute("SELECT run_uid, status FROM run_observations").fetchall(), [("run", "RUNNING")])
        original = site.read_bytes()
        (self.root / "pool.db").rename(self.root / "offline.db")
        saved = self.polaris("sync")
        self.assertEqual(saved["recorded"], 1, saved)
        self.assertEqual(original, site.read_bytes())
        self.assertFalse(self.polaris("sync").get("recorded"))
        with ReadOnlyRepository(self.db) as repo:
            self.assertEqual(repo.get_entity("run")["status"], "RUNNING")
            self.assertEqual([a["path"] for a in repo.artifacts_for_entity(repo.get_entity("pool")["id"])],
                             [str(self.root / "pool.db")])

    def test_polaris_hourly_and_manual_share_discovery_and_exact_followup(self):
        self.register(machine="polaris")
        manual = self.polaris("preview", "R", selection=True)
        self.assertEqual(manual["changes"][0]["status"], "RUNNING")
        result = self.polaris("poll", "R")
        self.assertEqual(result["changes"], manual["changes"])
        self.assertEqual(result["discovered"], 1)
        plan = resolve_plan("study", self.config, run_uid="run", machine="polaris")
        self.assertEqual([case.job_id for case in plan.pbs_jobs], [self.job])
        self.scheduler_calls.clear()
        self.polaris("poll", "R")
        self.assertEqual(self.scheduler_calls, ["qstat"])

    def test_polaris_standalone_retained_finish_is_visible_without_a_receipt(self):
        self.register(machine="polaris")
        result = self.polaris("refresh-selection", "F", selection=True)
        self.assertEqual(result["changes"][0]["status"], "SUCCESS", result)
        with ReadOnlyRepository(self.db) as repo:
            evidence = json.loads(repo.get_entity("run")["metadata_json"])[STATUS_SYNC_OBSERVATION]
            self.assertEqual((evidence["job_id"], evidence["evidence_kind"]), (self.job, "pbs_output_paths"))

    def test_polaris_running_allocation_does_not_promote_idle_worker(self):
        self.register(machine="polaris", pool=True)
        result = self.polaris("poll", "R")
        self.assertEqual(result["discovered"], 1)
        self.assertFalse(result["changes"])
        with ReadOnlyRepository(self.db) as repo:
            self.assertEqual(repo.get_entity("run")["status"], "PENDING")

    def test_polaris_native_resubmission_after_expired_receipt(self):
        self.register(machine="polaris", pool=True)
        self.receipt(self.child, "F")
        result = self.polaris("poll", "Q")
        self.assertEqual((result["discovered"], result["recorded"]), (1, 1), result)
        with ReadOnlyRepository(self.db) as repo:
            evidence = json.loads(repo.get_entity("run")["metadata_json"])[STATUS_SYNC_OBSERVATION]
            self.assertEqual((evidence["job_id"], evidence["job_state"]), (self.job, "Q"))

    def test_polaris_successful_allocation_does_not_overwrite_interrupted_worker(self):
        self.register(machine="polaris", pool=True, active=self.job)
        with closing(sqlite3.connect(self.root / "pool.db")) as db, db:
            db.execute("ALTER TABLE runs ADD COLUMN finished_at")
            db.execute("UPDATE runs SET status='INTERRUPTED', finished_at=?",
                       ((self.now - timedelta(minutes=6)).isoformat(),))
        result = self.polaris("poll", "F")
        self.assertEqual(result["changes"][0]["status"], "INTERRUPTED")
        with closing(sqlite3.connect(Path(os.environ["DLITE_HOME"]) / "operations.sqlite")) as db:
            self.assertEqual(db.execute("SELECT job_state, exit_code FROM job_observations").fetchall(), [("F", 0)])
            self.assertEqual(db.execute("SELECT status FROM run_observations").fetchall(), [("INTERRUPTED",)])
        # The next hourly check still follows the interrupted pool.
        self.assertEqual(self.polaris("poll", "F")["checked"], 1)

    def test_hidden_job_id_cannot_be_discovered_as_another_run(self):
        self.register(machine="polaris")
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="other", type="simulation", name="Other", status="RUNNING",
                               path=str(self.root.parent / "other"), metadata={"machine": "polaris", "job_id": self.job})
            repo.add_relation(source_uid="other", relation_type="member_of", target_uid="study")
        result = self.polaris("preview", "R", selection=True)
        self.assertEqual((result["discovered"], result["recordable"]), (0, 0))

    def test_pbs_pending_pool_uses_dependency_head(self):
        self.register(pool=True)
        self.receipt(self.job, "Q")
        self.receipt(self.child, "Q", dependency=f"afterok:{self.job}")
        self.verify_sync(self.job)
        self.assertEqual(self.scheduler_calls, [{self.job, self.child}])

    def test_pbs_active_claim_retains_worker_job(self):
        self.register(pool=True, active=self.job)
        self.receipt(self.job, "R")
        self.receipt(self.child, "Q", dependency=f"afterok:{self.job}")
        self.verify_sync(self.job, "RUNNING")
        self.assertEqual(self.scheduler_calls, [{self.job, self.child}])

    def test_pbs_prepared_standalone_without_job_or_log(self):
        self.register()
        self.receipt(self.job, "Q")
        self.verify_sync(self.job)

    def test_pool_records_short_afterok_and_held_successor(self):
        self.register(pool=True)
        self.receipt(self.job, "Q")
        self.receipt(self.child, "H", dependency="afterok:71001")
        self.verify_sync(self.job)

    def test_unconfirmed_pbs_state_does_not_replace_verified_submission(self):
        self.register(pool=True)
        self.receipt(self.job, "H")
        _, preview = self.preview()
        self.assertIsNone(preview)

    def test_receipt_for_other_project_is_not_polled(self):
        self.register()
        self.receipt(self.job, "Q", project="other")
        _, preview = self.preview()
        self.assertIsNone(preview)
        self.assertFalse(self.scheduler_calls)

    def test_slurm_prepared_standalone_uses_matching_directory(self):
        self.register(machine="perlmutter")
        self.receipt("27182", "PENDING")
        self.verify_sync("27182")
