"""Exercise the rendered login-host reader, local preview and catalog write together."""

from contextlib import closing, contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
import pwd
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dlite.core.hpc_history import history_store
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
        self.history_calls = []
        self.accounted = {}
        self.hosts = []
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
            self.hosts.append(args[-2])
            with redirect_stdout(StringIO()) as output:
                exec(compile(kwargs["input"], "<remote-reader>", "exec"), {})
            return SimpleNamespace(returncode=0, stdout=output.getvalue())
        if args[0] == "qstat":
            ids = self.jobs.keys() & set(args)
            self.assertIn("-x", args)
            self.scheduler_calls.append(ids)
            jobs = {job: {"job_state": self.jobs[job]} for job in ids}
            return SimpleNamespace(returncode=0, stdout=json.dumps({"Jobs": jobs}).encode())
        if args[0] == "squeue":
            ids = next(arg for arg in args if arg.startswith("--jobs="))[7:].split(",")
            self.scheduler_calls.append(set(ids))
            self.assertIn("--format=%i|%T|%V|%S|%Z|%u", args)
            owner = pwd.getpwuid(os.getuid()).pw_name
            lines = []
            for job in ids:
                if job in self.accounted:
                    continue
                root = self.root.parent / "work" if job == "314" else self.root
                start = self.started[:-1] if self.jobs[job] == "RUNNING" else "N/A"
                lines.append(f"{job}|{self.jobs[job]}|{self.submitted[:-1]}|{start}|{root}|{owner}")
            return SimpleNamespace(returncode=0, stdout="\n".join(lines))
        if args[0] == "sacct" and any(arg.startswith("--starttime=") for arg in args):
            self.history_calls.append(args)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == "sacct":
            ids = next(arg for arg in args if arg.startswith("--jobs="))[7:].split(",")
            self.scheduler_calls.append(("sacct", set(ids)))
            owner = pwd.getpwuid(os.getuid()).pw_name
            finish = (self.now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S")
            lines = [f"{jid}|{owner}|perlmutter|{state}|{self.submitted[:-1]}|{self.started[:-1]}|{finish}|0:0|{path}"
                     for jid in ids for state, path in self.accounted[jid]]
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
            return dlite_submit.prepare_target(job.identity, job.prepared_at)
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
        with closing(sqlite3.connect(dlite_submit.operations_path())) as db, db:
            db.execute("DELETE FROM prepared_jobs WHERE machine='aurora'")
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
                             {"pool", "hidden", "elsewhere"})

    def test_prepared_only_uses_site_database_without_checking_workers(self):
        self.register(machine="polaris", pool=True)
        job = self.prepare("pool", "pool")
        dlite_submit.record((*job.identity, self.job, job.prepared_at, None, None, None))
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

    def test_hourly_preparations_without_eligible_worker_sources(self):
        for machine, source in (("aurora", "aurora"), ("perlmutter", "database")):
            with self.subTest(machine=machine):
                self.register(machine=machine)
                self.prepare("run", "simulation")
                with LiteRepository(self.db) as repo, repo.conn as db:
                    db.execute("UPDATE entity SET status='SUCCESS' WHERE uid='run'")
                with self.forbid_worker_access(self.root):
                    result = self.polaris("poll", source=source)
                self.assertEqual(result.get("prepared_checked"), 1, result)
                self.assertEqual(result.get("checked"), 0, result)

    def test_prepared_checks_use_only_the_selected_ssh_account(self):
        self.register()
        with LiteRepository(self.db) as repo, repo.conn as db:
            db.execute("UPDATE entity SET metadata_json=? WHERE uid='run'",
                       (json.dumps({"machine": "aurora", "ssh_host": "worker@aurora"}),))
        self.prepare("run", "simulation")
        result = self.polaris("refresh-selection", selection=True, prepared_only=True)
        self.assertEqual(self.hosts, ["worker@aurora"])
        self.assertEqual(result.get("prepared_checked"), 1, result)
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="other", type="simulation", name="Other account", status="SUCCESS",
                               path=str(self.root.parent / "other"), metadata={"machine": "aurora"})
            repo.add_relation(source_uid="other", relation_type="member_of", target_uid="study")
        self.prepare("other", "simulation")
        result = self.polaris("poll", source="aurora")
        self.assertEqual(result.get("prepared_checked"), 1, result)
        self.assertEqual(self.polaris("refresh-selection", selection=True, prepared_only=True)["state"], "unavailable")

    def test_project_buttons_honor_the_prepared_perlmutter_account(self):
        self.register(machine="perlmutter", pool=True)
        with LiteRepository(self.db) as repo, repo.conn as db:
            db.execute("UPDATE entity SET metadata_json=? WHERE uid='pool'",
                       (json.dumps({"machine": "perlmutter", "ssh_host": "worker@perlmutter"}),))
        self.prepare("pool", "pool")
        for source in ("database", "folders"):
            with self.subTest(source=source):
                result = self.polaris("refresh", source=source)
                self.assertEqual(result.get("prepared_checked"), 1, result)
                self.assertEqual(self.hosts[-1], "worker@perlmutter")

    def test_aurora_hourly_checks_eligible_workers_and_manual_reads_the_whole_pool(self):
        self.register(pool=True, active=self.job)
        self.prepare("pool", "pool")
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="done", name="Done", type="simulation", status="SUCCESS",
                               path=str(self.root / "b"), metadata={"case_id": "b"})
            for parent in ("study", "pool"):
                repo.add_relation(source_uid="done", relation_type="member_of", target_uid=parent)
        with closing(sqlite3.connect(self.root / "pool.db")) as db, db:
            db.execute("INSERT INTO runs VALUES ('b','b/input.toml','SUCCESS',NULL,NULL)")
        result = self.polaris("poll", "R", source="aurora")
        self.assertEqual((result["checked"], result["prepared_checked"]), (1, 1), result)
        self.assertEqual(result["changes"][0]["status"], "RUNNING")
        self.assertEqual(self.scheduler_calls, ["qselect", "qstat"])
        self.assertEqual(self.polaris("refresh-selection", "R", selection=True)["checked"], 2)

    def test_aurora_standalone_site_receipt_becomes_exact_pbs_followup(self):
        self.register()
        self.receipt(self.job, "Q")
        with self.forbid_worker_access(self.root):
            result = self.polaris("poll", "Q", source="aurora")
        self.assertEqual(result.get("recorded"), 1, result)
        self.assertEqual(self.scheduler_calls, ["qselect", "qstat"])
        plan = resolve_plan("study", self.config, run_uid="run", machine="aurora")
        self.assertEqual([case.job_id for case in plan.pbs_jobs], [self.job])

    def test_perlmutter_poll_checks_pool_and_receipt_only_standalone_once(self):
        self.register(machine="perlmutter", pool=True, active="314")
        with closing(sqlite3.connect(self.root / "pool.db")) as db, db:
            db.execute("ALTER TABLE runs RENAME COLUMN pbs_job_id TO slurm_job_id")
        self.receipt("314", "RUNNING")
        self.root = self.root.parent / "single"
        self.target = ("single", "simulation")
        with LiteRepository(self.db) as repo, repo.conn as db:
            repo.upsert_entity(uid="single", name="Single", type="simulation", status="PREPARED",
                               path=str(self.root), metadata={"machine": "perlmutter"})
            repo.add_relation(source_uid="single", relation_type="member_of", target_uid="study")
            db.execute("UPDATE entity SET updated_at=? WHERE uid='single'",
                       ((self.now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),))
        self.receipt("27182", "PENDING")
        with (patch("dlite.menubar.status_sync.connection_options", return_value=()),
              patch("dlite.menubar.status_sync.subprocess.run", side_effect=self.command),
              self.forbid_worker_access(self.root)):
            result = run(SimpleNamespace(action="poll", source="database", project_uid="study", config_dir=self.config))
        self.assertEqual(result.get("checked"), 2, result)
        self.assertEqual(self.scheduler_calls, [{"314", "27182"}])
        self.assertEqual(result["tracking"]["machine"], "perlmutter")
        self.assertEqual(result["tracking"]["state"], "offer")
        self.assertEqual(len(self.hosts), 1)
        self.assertEqual({r["uid"]: r["status"] for r in result["changes"]},
                         {"run": "RUNNING", "single": "PENDING"})
        # On the next check the local job IDs overlap the site receipts.
        self.scheduler_calls.clear()
        with (patch("dlite.menubar.status_sync.connection_options", return_value=()),
              patch("dlite.menubar.status_sync.subprocess.run", side_effect=self.command),
              self.forbid_worker_access(self.root)):
            again = run(SimpleNamespace(action="poll", source="database", project_uid="study", config_dir=self.config))
        self.assertEqual(again.get("checked"), 2, again)
        self.assertFalse(again.get("changes"), again)
        self.assertEqual(self.scheduler_calls, [{"314", "27182"}])

    def perlmutter(self, action, *, payload=None):
        args = SimpleNamespace(action=action, source="perlmutter", config_dir=self.config, project_uid="study")
        with (patch("dlite.menubar.status_sync.connection_options", return_value=()),
              patch("dlite.menubar.status_sync.subprocess.run", side_effect=self.command),
              patch("sys.stdin", StringIO(json.dumps(payload)))):
            return run(args)

    def test_aurora_reconciles_receipt_finish_then_syncs_from_database_only(self):
        self.register()
        self.receipt(self.job, "F")
        site = Path(os.environ["DLITE_HOME"]) / "operations.sqlite"
        before, local = site.read_bytes(), self.db.read_bytes()
        with self.forbid_worker_access(self.root):
            preview = self.polaris("preview", "F", source="aurora")
            self.assertEqual(preview.get("recordable"), 1, preview)
            self.assertEqual(site.read_bytes(), before)
            remote = self.polaris("reconcile", "F", source="aurora")
            self.assertEqual(remote.get("reconciled"), 1, remote)
            self.assertEqual(self.db.read_bytes(), local)
            snapshot = site.read_bytes()
            synced = self.polaris("sync", source="aurora")
            self.assertEqual(synced["changes"][0]["status"], "SUCCESS", synced)
            retry = self.polaris("sync", selection=True)
            self.assertEqual((retry.get("unchanged"), retry.get("recorded")), (1, 0), retry)
            self.assertEqual(site.read_bytes(), snapshot)
        self.assertEqual(self.scheduler_calls, ["qstat", "qstat"])

    def test_perlmutter_accounting_then_sync_and_retry_never_requery_history(self):
        self.register(machine="perlmutter")
        self.receipt("200", "COMPLETED")
        self.accounted["200"] = [("COMPLETED", self.root)]
        site = Path(os.environ["DLITE_HOME"]) / "operations.sqlite"
        before, local = site.read_bytes(), self.db.read_bytes()
        with self.forbid_worker_access(self.root):
            preview = self.perlmutter("preview")
            self.assertEqual(preview.get("recordable"), 1, preview)
            self.assertEqual(site.read_bytes(), before)
            remote = self.perlmutter("reconcile")
            self.assertEqual(remote.get("reconciled"), 1, remote)
            self.assertEqual(self.db.read_bytes(), local)
            snapshot = site.read_bytes()
            synced = self.perlmutter("sync")
            self.assertEqual(synced["changes"][0]["status"], "SUCCESS", synced)
            self.assertEqual(site.read_bytes(), snapshot)
            self.assertEqual(self.scheduler_calls, [{"200"}, ("sacct", {"200"})] * 2)
            self.scheduler_calls.clear()
            self.assertEqual(self.perlmutter("poll")["checked"], 0)
            self.assertEqual(self.scheduler_calls, [])
            payload = dict(database_path=str(self.db), machine=self.machine, run_uids=["run"])
            again = self.perlmutter("refresh-selection", payload=payload)
            self.assertEqual((again.get("recorded"), again.get("unchanged")), (0, 1), again)
            self.assertEqual(self.scheduler_calls, [{"200"}])
        with ReadOnlyRepository(self.db) as repo:
            row = repo.get_entity("run")
            evidence = json.loads(row["metadata_json"])[STATUS_SYNC_OBSERVATION]
            self.assertEqual((evidence["evidence_kind"], evidence["exit_code"]), ("slurm_accounting", 0))
            self.assertEqual(evidence["finished_at"], evidence["status_at"])

    def test_perlmutter_rejects_wrong_directory_and_reused_id_then_accepts_unique_finish(self):
        self.register(machine="perlmutter")
        with LiteRepository(self.db) as repo, repo.conn as db:
            db.execute("UPDATE entity SET metadata_json=? WHERE uid='run'",
                       (json.dumps({"machine": self.machine, "job_id": "201"}),))
        right, wrong = ("TIMEOUT", self.root), ("COMPLETED", self.root.parent)
        with self.forbid_worker_access(self.root):
            for rows in ([wrong], [right, wrong]):
                self.accounted["201"] = rows
                result = self.perlmutter("refresh")
                self.assertEqual(result.get("recorded"), 0, result)
            self.accounted["201"] = [right]
            result = self.perlmutter("poll")
            self.assertEqual(result["changes"][0]["status"], "INTERRUPTED", result)
            self.assertEqual(result["discovered"], 1)

    def test_perlmutter_ended_allocation_does_not_finish_running_pool_worker(self):
        self.register(machine="perlmutter", pool=True, active="314")
        with closing(sqlite3.connect(self.root / "pool.db")) as db, db:
            db.execute("ALTER TABLE runs RENAME COLUMN pbs_job_id TO slurm_job_id")
        self.receipt("314", "COMPLETED")
        self.accounted["314"] = [("COMPLETED", self.root)]
        result = self.perlmutter("refresh")
        self.assertEqual(result["recorded"], 0, result)
        self.assertEqual(result["reported_active"][0]["uid"], "run")
        self.scheduler_calls.clear()
        retry = self.perlmutter("refresh")
        self.assertEqual(retry["recorded"], 0, retry)
        self.assertEqual(self.scheduler_calls, [{"314"}])
        with closing(sqlite3.connect(Path(os.environ["DLITE_HOME"]) / "operations.sqlite")) as db:
            self.assertEqual(db.execute("SELECT job_state FROM job_observations").fetchone(), ("COMPLETED",))
            self.assertEqual(db.execute("SELECT count(*) FROM run_observations").fetchone(), (0,))

    def test_perlmutter_bare_worker_claim_predating_recycled_queue_job_is_not_confirmed(self):
        self.register(machine="perlmutter", pool=True, active="314")
        with closing(sqlite3.connect(self.root / "pool.db")) as db, db:
            db.execute("ALTER TABLE runs RENAME COLUMN pbs_job_id TO slurm_job_id")
            db.execute("UPDATE runs SET started_at=?", ((self.now - timedelta(hours=3)).isoformat(),))
        with LiteRepository(self.db) as repo, repo.conn as db:
            db.execute("UPDATE entity SET updated_at=datetime('now', '-4 hours')")
        self.jobs["314"] = "RUNNING"
        result = self.perlmutter("poll")
        self.assertEqual(result.get("recorded"), 0, result)
        self.assertEqual(result["reported_active"][0]["uid"], "run")
        self.accounted["314"] = [("COMPLETED", self.root)]
        self.perlmutter("poll")
        self.assertEqual(self.scheduler_calls, [{"314"}, {"314"}])

    def test_dashboard_batches_projects_by_exact_account_in_request_order(self):
        projects, requests = [], []
        for index, (project, account) in enumerate((("a", None), ("b", "other@perlmutter"), ("c", None))):
            database = self.root.parent / (project + ".sqlite")
            projects.append(dict(uid=project, database=str(database)))
            job = str(301 + index)
            with LiteRepository(database) as repo:
                repo.upsert_entity(uid=project, type="project", name=project)
                info = {"machine": "perlmutter", "job_id": job, "ssh_host": account}
                repo.upsert_entity(uid="run", type="simulation", name=project, status="PENDING",
                                   path=str(self.root), metadata=info)
                repo.add_relation(source_uid="run", relation_type="member_of", target_uid=project)
                with repo.conn:
                    repo.conn.execute("UPDATE entity SET updated_at=datetime('now', '-2 hours')")
            self.jobs[job] = "RUNNING"
            requests.append(dict(project_uid=project, source="selection", automatic=False, selection=dict(
                machine="perlmutter", database_path=str(database), run_uids=["run"])))
        save_user_index({"schema_version": 1, "projects": projects}, self.config)
        with self.forbid_worker_access(self.root):
            results = self.perlmutter("refresh-batch", payload=requests)
            self.assertEqual([r.get("recorded") for r in results], [1, 1, 1], results)
            self.assertEqual([r["changes"][0]["name"] for r in results], ["a", "b", "c"])
            self.assertEqual(self.hosts, ["perlmutter.nersc.gov", "other@perlmutter"])
            self.assertEqual(self.scheduler_calls, [{"301", "303"}, {"302"}])
            self.scheduler_calls.clear()
            hourly = [dict(project_uid=p["uid"], source="database", automatic=True) for p in projects]
            hourly.insert(1, dict(project_uid="missing", source="database", automatic=True))
            results = self.perlmutter("refresh-batch", payload=hourly)
            self.assertEqual([r["state"] for r in results], ["current", "unavailable", "current", "current"], results)
            self.assertEqual(self.scheduler_calls, [{"301", "303"}, {"302"}])
            self.assertEqual([r.get("unchanged") for r in results], [1, None, 1, 1])
            self.assertEqual(len(self.history_calls), 1)
            with history_store(self.config) as db:
                self.assertEqual(db.execute("SELECT machine FROM history_source").fetchall()[0][0], "perlmutter")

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

    def test_manual_history_reuses_owner_discovery_and_leaves_preview_read_only(self):
        self.register(machine="polaris")
        self.polaris("preview", "R", selection=True)
        with history_store(self.config) as history:
            self.assertIsNone(history)
        self.scheduler_calls.clear()
        self.polaris("refresh-selection", "R", selection=True)
        self.assertEqual(self.scheduler_calls, ["qselect", "qstat"])
        with history_store(self.config) as history:
            row = history.execute("SELECT job_id, owner, path FROM hpc_jobs").fetchone()
            self.assertEqual(tuple(row), (self.job, "user", str(self.root)))

    def test_only_due_poll_can_add_owner_lookup_to_exact_job_check(self):
        self.register(machine="polaris")
        self.receipt(self.job, "R")
        self.polaris("refresh-selection", "R", selection=True)
        self.assertEqual(self.scheduler_calls, ["qstat"])
        self.scheduler_calls.clear()
        self.polaris("poll", "R")
        self.assertEqual(self.scheduler_calls, ["qselect", "qstat"])
        self.scheduler_calls.clear()
        self.polaris("poll", "R")
        self.assertEqual(self.scheduler_calls, ["qstat"])

    def test_history_write_failure_does_not_discard_verified_status(self):
        self.register(machine="polaris")
        with patch("dlite.menubar.status_sync.save_history", side_effect=sqlite3.OperationalError("busy")):
            result = self.polaris("refresh-selection", "R", selection=True)
        self.assertTrue(result["history_error"])
        self.assertEqual(result["recorded"], 1)
        with ReadOnlyRepository(self.db) as repo:
            self.assertEqual(repo.get_entity("run")["status"], "RUNNING")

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
