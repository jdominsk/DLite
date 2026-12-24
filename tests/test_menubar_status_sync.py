from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from dlite.core.repository import LiteRepository
from dlite.core.run_evidence import current_job_id, recorded_job_id
from dlite.core.user_config import save_user_index
from dlite.menubar.snapshot import STATUS_SYNC_OBSERVATION, observation, run_state
from dlite.menubar.status_sync import run
from dlite.menubar.status_sync_apply import apply_status_sync, preview_status_sync
from dlite.menubar.status_sync_plan import StatusSyncPlan, resolve_plan


class MenuBarStatusSyncTest(unittest.TestCase):
    project = "project_a"
    pool_path = "/pscratch/sd/t/test/gx/pool.sqlite"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name) / "config"
        self.db = Path(tmp.name).resolve() / "project.sqlite"
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.old = self.now - timedelta(hours=2)
        save_user_index({
            "schema_version": 1,
            "projects": [{"uid": self.project, "database": str(self.db)}],
        }, self.config)
        with LiteRepository(self.db) as repo:
            for project in (self.project, "project_b"):
                repo.upsert_entity(uid=project, type="project", name=project)
            repo.upsert_entity(uid="pool", type="pool", name="GX pool", path=self.pool_path,
                               metadata={"code": "GX"})
            for project in (self.project, "project_b"):
                repo.add_relation(source_uid="pool", relation_type="member_of", target_uid=project)
            for case, project in (("case_a", self.project), ("case_a2", self.project), ("case_b", "project_b")):
                repo.upsert_entity(
                    uid=case, type="simulation", name=f"GX {case}", status="PENDING",
                    scientific_status="validated", path=f"/pscratch/sd/t/test/gx/{case}",
                    description="Original case description", metadata={"case_id": case, "origin": "workflow"},
                )
                for parent in ("pool", project):
                    repo.add_relation(source_uid=case, relation_type="member_of", target_uid=parent)
            repo.add_artifact(entity_uid="case_a", kind="history", path="outputs/history.nc")
            repo.add_relation(source_uid="case_a2", relation_type="restarts_from", target_uid="case_a")
            with repo.conn:
                repo.conn.execute("UPDATE entity SET updated_at = ?", (self.old.strftime("%Y-%m-%d %H:%M:%S"),))

    def remote(self, uid: str = "case_a", **fields: object) -> dict[str, object]:
        return {
            "pool_path": self.pool_path,
            "case_id": uid,
            "run_dir": uid,
            "status": "DONE",
            "observed_at": self.now.isoformat(),
            "status_at": (self.now - timedelta(minutes=5)).isoformat(),
            **fields,
        }

    def plan(self) -> StatusSyncPlan:
        return resolve_plan(self.project, self.config)

    def refresh_run(self, uid, response=None, database=None):
        request = {"run_uid": uid, "database_path": str(database or self.db)}
        args = SimpleNamespace(action="refresh-run", project_uid=self.project, config_dir=self.config, source="database")
        with (patch("dlite.menubar.status_sync.json.load", return_value=request),
              patch("dlite.menubar.status_sync.connection_options", return_value=()),
              patch("dlite.menubar.status_sync.subprocess.run",
                    return_value=SimpleNamespace(returncode=0, stdout=json.dumps(response))) as ssh):
            result = run(args)
        if response is None:
            ssh.assert_not_called()
            self.assertEqual(result["state"], "unavailable")
        else:
            ssh.assert_called_once()
        return result, ssh

    def refresh_selection(self, uids, machine, *responses):
        request = {"run_uids": uids, "database_path": str(self.db), "machine": machine}
        args = SimpleNamespace(action="refresh-selection", project_uid=self.project,
                               config_dir=self.config, source="selection")
        with (patch("dlite.menubar.status_sync.json.load", return_value=request),
              patch("dlite.menubar.status_sync.connection_options", return_value=()),
              patch("dlite.menubar.status_sync.subprocess.run",
                    side_effect=[SimpleNamespace(returncode=0, stdout=json.dumps(r)) for r in responses]) as ssh):
            result = run(args)
        self.assertEqual(ssh.call_count, len(responses))
        for call in ssh.call_args_list:
            compile(call.kwargs["input"], "remote_reader", "exec")
        return result, ssh.call_args_list

    def test_filtered_refresh_uses_one_request_for_selected_pools_and_excludes_other_databases(self):
        with LiteRepository(self.db) as repo:
            for pool in ("included", "excluded"):
                repo.upsert_entity(uid=pool, type="pool", name=pool, path=f"/pscratch/{pool}/pool.db")
                repo.add_relation(source_uid=pool, relation_type="member_of", target_uid=self.project)
                for suffix in ("1", "2"):
                    uid = pool + suffix
                    repo.upsert_entity(uid=uid, type="simulation", name=uid, status="PENDING",
                                       path=f"/pscratch/{pool}/{uid}", metadata={"case_id": uid})
                    for parent in (self.project, pool):
                        repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=parent)
        result, calls = self.refresh_selection(["case_a", "included1"], "perlmutter", {
            "observations": [self.remote("case_a", status="PENDING"),
                             self.remote("case_a2"),
                             self.remote("included1", pool_path="/pscratch/included/pool.db", status="PENDING"),
                             self.remote("included2", pool_path="/pscratch/included/pool.db", status="PENDING")],
            "checked": 4, "skipped": 0, "pool_counts": [2, 2], "unreadable_pools": 0,
        })
        program = calls[0].kwargs["input"]
        self.assertIn("perlmutter.nersc.gov", calls[0].args[0])
        self.assertIn("/pscratch/included/pool.db", program)
        self.assertNotIn("/pscratch/excluded", program)
        self.assertNotIn("case_b", program)
        self.assertIn("case_a2", program)
        self.assertIn("included2", program)
        self.assertEqual((result["recorded"], result["skipped"]), (4, 0))
        with LiteRepository(self.db) as repo:
            for uid in ("case_a2", "included2"):
                self.assertIn(STATUS_SYNC_OBSERVATION, json.loads(repo.get_entity(uid)["metadata_json"]))
            for uid in ("case_b", "excluded1", "excluded2"):
                self.assertNotIn(STATUS_SYNC_OBSERVATION, json.loads(repo.get_entity(uid)["metadata_json"]))

    def test_filtered_refresh_checks_the_entire_large_pool_with_selected_cases_first(self):
        with LiteRepository(self.db) as repo:
            for i in range(15):
                uid = f"unselected-{i}"
                repo.upsert_entity(uid=uid, type="simulation", name=uid, status="running",
                                   path=f"/pscratch/{uid}", metadata={"case_id": uid})
                for parent in ("pool", self.project):
                    repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=parent)
        selected = ["case_a2", "case_a"]
        plan = resolve_plan(self.project, self.config, machine="perlmutter", run_uids=frozenset(selected))
        pool, = plan.pools
        self.assertEqual((len(pool.cases), pool.required_count, plan.skipped), (17, 2, 0))
        self.assertEqual({case.uid for case in pool.cases[:2]}, set(selected))
        result, calls = self.refresh_selection(selected, "perlmutter", {
            "checked": 17, "skipped": 15, "observations": [self.remote(), self.remote("case_a2")],
            "unreadable_pools": 0, "pool_counts": [17],
        })
        self.assertEqual((result["recorded"], result["skipped"]), (2, 15))
        self.assertIn("unselected-14", calls[0].kwargs["input"])

    def test_pbs_pool_selection_includes_other_members_and_requires_unique_identities(self):
        for machine in ("polaris", "aurora"):
            with self.subTest(machine=machine):
                with LiteRepository(self.db) as repo, repo.conn as db:
                    db.execute("UPDATE entity SET path=?, metadata_json=? WHERE uid='pool'",
                               ("/work/pool.db", json.dumps({"machine": machine})))
                    for uid in ("case_a", "case_a2"):
                        db.execute("UPDATE entity SET path=?, metadata_json=? WHERE uid=?",
                                   (f"/work/{uid}", json.dumps({"case_id": uid}), uid))
                options = {"machine": machine, "run_uids": frozenset({"case_a"})}
                plan = resolve_plan(self.project, self.config, **options)
                pool, = plan.pools
                self.assertEqual([case.uid for case in pool.cases], ["case_a", "case_a2"])
                self.assertEqual((pool.required_count, plan.skipped), (1, 0))
                with LiteRepository(self.db) as repo, repo.conn as db:
                    db.execute("UPDATE entity SET metadata_json=? WHERE uid='case_a2'",
                               (json.dumps({"case_id": "case_a"}),))
                ambiguous = resolve_plan(self.project, self.config, **options)
                self.assertFalse(ambiguous.parts())
                self.assertEqual(ambiguous.skipped, 1)

    def test_empty_stale_mixed_or_invalid_selection_never_opens_ssh(self):
        with LiteRepository(self.db) as repo:
            for uid, host in (("foreign", "login.example.org"), ("bad", "-oUnsafe")):
                repo.upsert_entity(uid=uid, type="simulation", name=uid, status="running",
                                   path=f"/work/{uid}", metadata={"machine": "flux", "remote_host": host, "job_id": "44"})
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=self.project)
        for uids, machine in (([], "perlmutter"), (["case_a"], "aurora"), (["case_a", "case_b"], "perlmutter"),
                              (["case_a", "foreign"], "flux"), (["bad"], "flux"), (["case_a"], "")):
            with self.subTest(uids=uids, machine=machine):
                result, _ = self.refresh_selection(uids, machine)
                self.assertEqual(result["state"], "unavailable")

    def test_selected_systems_use_recorded_hosts_and_exact_scheduler_ids(self):
        cases = [
            ("flux", {"machine": "flux", "remote_host": "user@flux-login2", "slurm_job_id": "123"},
             "flux", "user@flux-login2", "123"),
            ("other", {"machine": "flux", "remote_host": "user@flux-login2", "job_id": "999"},
             "flux", "user@flux-login2", "999"),
            ("custom", {"machine": "new.example.org", "job_id": "134"}, "new.example.org", "new.example.org", "134"),
            ("west", {"machine": "WEST", "target_machine": "perlmutter", "scheduler_job_id": "135"},
             "perlmutter", "perlmutter.nersc.gov", "135"),
            ("aurora", {"machine": "aurora", "pbs_job_id": "334.aurora-pbs"},
             "aurora", "aurora.alcf.anl.gov", "334.aurora-pbs"),
            ("pbs", {"machine": "cluster", "job_id": "784.pbs"}, "cluster", "cluster", "784.pbs"),
        ]
        with LiteRepository(self.db) as repo:
            for uid, info, *_ in cases:
                repo.upsert_entity(uid=uid, type="simulation", name=uid, status="running",
                                   path=f"/work/{uid}", metadata=info)
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=self.project)
        for uid, _, machine, host, job in cases:
            if uid == "other":
                continue
            with self.subTest(machine=machine):
                pbs = "." in job
                reading = {"status": "RUNNING", "job_state": "R" if pbs else "RUNNING", "job_id": job,
                           "observed_at": self.now.isoformat(), "run_dir": f"/work/{uid}",
                           "evidence": "Slurm working directory"}
                result, calls = self.refresh_selection([uid], machine, {
                    "checked": 1, "skipped": 0, "observations": [reading],
                })
                self.assertEqual(result["recorded"], 1)
                self.assertEqual(calls[0].args[0][-2], host)
                self.assertNotIn("/work/other", calls[0].kwargs["input"])
                if not pbs:
                    self.assertIn('"scoped": true', calls[0].kwargs["input"])
                with LiteRepository(self.db) as repo:
                    evidence = json.loads(repo.get_entity(uid)["metadata_json"])[STATUS_SYNC_OBSERVATION]
                    self.assertEqual(evidence["machine"], machine)
                    self.assertEqual(evidence["source"], "pbs" if pbs else "folders")

    def test_aurora_project_and_hourly_checks_follow_exact_job_on_registered_account(self):
        job = "334.aurora-pbs"
        with LiteRepository(self.db) as repo, repo.conn as db:
            repo.upsert_entity(uid="allocation", type="job", name="Allocation", status="PENDING",
                               metadata={"machine": "Aurora.alcf.anl.gov", "ssh_host": "worker@aurora",
                                         "pbs_job_id": job})
            repo.add_relation(source_uid="allocation", relation_type="member_of", target_uid=self.project)
            db.execute("UPDATE entity SET updated_at=? WHERE uid='allocation'",
                       (self.old.strftime("%Y-%m-%d %H:%M:%S"),))
        reading = {"status": "RUNNING", "job_state": "R", "job_id": job,
                   "observed_at": self.now.isoformat(), "status_at": (self.now - timedelta(minutes=20)).isoformat()}
        response = SimpleNamespace(returncode=0, stdout=json.dumps({"checked": 1, "skipped": 0, "observations": [reading]}))
        for action in ("poll", "refresh"):
            with (self.subTest(action=action), patch("dlite.menubar.status_sync.connection_options", return_value=()),
                  patch("dlite.menubar.status_sync.subprocess.run", return_value=response) as ssh):
                result = run(SimpleNamespace(action=action, source="aurora", project_uid=self.project,
                                             config_dir=self.config))
                self.assertEqual(result.get("checked"), 1, result)
                ssh.assert_called_once()
                self.assertEqual(ssh.call_args.args[0][-2], "worker@aurora")
                self.assertIn(job, ssh.call_args.kwargs["input"])
                self.assertNotIn(self.pool_path, ssh.call_args.kwargs["input"])
        with LiteRepository(self.db) as repo:
            self.assertEqual(repo.get_entity("allocation")["status"], "RUNNING")

    def test_selection_cannot_mix_a_default_login_and_another_account(self):
        with LiteRepository(self.db) as repo:
            for uid, fields in (("default", {}), ("other", {"ssh_host": "another@aurora"})):
                repo.upsert_entity(uid=uid, type="simulation", name=uid, status="PREPARED", path=f"/work/{uid}",
                                   metadata={"machine": "aurora", **fields})
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=self.project)
        result, _ = self.refresh_selection(["default", "other"], "aurora")
        self.assertIn("conflicting SSH destinations", result["message"])

    def test_inherited_machine_selects_only_its_own_pool_even_with_identical_paths(self):
        with LiteRepository(self.db) as repo:
            for machine in ("aurora", "flux"):
                pool = machine + "-pool"
                repo.upsert_entity(uid=pool, type="pool", name=pool, path="/work/remote/pool.db",
                                   metadata={"machine": machine})
                repo.add_relation(source_uid=pool, relation_type="member_of", target_uid=self.project)
                repo.upsert_entity(uid=machine, type="simulation", name=machine, status="PENDING",
                                   path="/work/remote/shared", metadata={"case_id": "shared"})
                for parent in (self.project, pool):
                    repo.add_relation(source_uid=machine, relation_type="member_of", target_uid=parent)
        result, calls = self.refresh_selection(["aurora"], "aurora", {
            "observations": [self.remote("shared", pool_path="/work/remote/pool.db", status="PENDING")],
            "checked": 1, "skipped": 0, "unreadable_pools": 0,
        })
        self.assertEqual(result["recorded"], 1)
        self.assertEqual(calls[0].args[0][-2], "aurora.alcf.anl.gov")
        self.assertIn("def _query_jobs(", calls[0].kwargs["input"])
        self.assertNotIn("def collect_slurm(", calls[0].kwargs["input"])
        self.assertNotIn(self.pool_path, calls[0].kwargs["input"])
        with LiteRepository(self.db) as repo:
            self.assertNotIn(STATUS_SYNC_OBSERVATION, json.loads(repo.get_entity("flux")["metadata_json"]))

    def test_refresh_run_checks_pool_and_reports_selected_case_status(self):
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="other", type="pool", name="Other", path="/pscratch/other.db")
            repo.upsert_entity(uid="outside", type="simulation", name="Outside", status="running",
                               path="/pscratch/outside", metadata={"case_id": "outside"})
            for uid, parent in (("other", self.project), ("outside", self.project), ("outside", "other")):
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=parent)
        result, ssh = self.refresh_run("case_a2", {
            "observations": [self.remote("case_a2", status="PENDING"), self.remote()],
            "checked": 2, "skipped": 0, "unreadable_pools": 0,
        })
        program = ssh.call_args.kwargs["input"]
        self.assertLess(program.index('"case_id": "case_a2"'), program.index('"case_id": "case_a"'))
        self.assertNotIn("/pscratch/other.db", program)
        self.assertNotIn("case_b", program)
        self.assertEqual((result["selected_status"], result["recorded"], result["applied"]), ("PENDING", 2, 1))
        with LiteRepository(self.db) as repo:
            self.assertEqual(repo.get_entity("case_a")["status"], "SUCCESS")
            self.assertIn(STATUS_SYNC_OBSERVATION, json.loads(repo.get_entity("case_a")["metadata_json"]))
            self.assertEqual(repo.get_entity("outside")["status"], "running")
            self.assertEqual(repo.get_entity("case_b")["status"], "PENDING")
            self.assertIn(STATUS_SYNC_OBSERVATION, json.loads(repo.get_entity("case_a2")["metadata_json"]))
        pool, = resolve_plan(self.project, self.config, run_uid="case_a2").pools
        self.assertEqual([case.uid for case in pool.cases], ["case_a2", "case_a"])
        self.assertEqual(pool.required_count, 1)

    def test_refresh_run_rejects_another_project_case_in_remote_response(self):
        result, _ = self.refresh_run("case_a2", {
            "observations": [self.remote("case_b")], "checked": 2, "skipped": 1, "unreadable_pools": 0,
        })
        self.assertEqual(result["skipped"], 2)
        self.assertNotIn("selected_status", result)
        with LiteRepository(self.db) as repo:
            for uid in ("case_a", "case_a2", "case_b"):
                self.assertEqual(repo.get_entity(uid)["status"], "PENDING")
                self.assertNotIn(STATUS_SYNC_OBSERVATION, json.loads(repo.get_entity(uid)["metadata_json"]))

    def test_refresh_run_rejects_wrong_project_database_host_and_ambiguous_identity_before_ssh(self):
        self.refresh_run("case_b")
        self.refresh_run("case_a", database=self.config / "wrong.sqlite")
        self.refresh_run("")
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="case_a2", type="simulation", name="Duplicate", status="completed",
                               path="/pscratch/another", metadata={"case_id": "case_a"})
        self.refresh_run("case_a")
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="case_a", type="simulation", name="Elsewhere", status="running",
                               path="ssh://flux/pscratch/example", metadata={"case_id": "case_a"})
        self.refresh_run("case_a")

    def test_refresh_run_excludes_ambiguous_members_and_other_sites_or_hosts(self):
        with LiteRepository(self.db) as repo:
            for uid, fields in (
                ("other-site", {"machine": "aurora"}),
                ("other-host", {"machine": "perlmutter", "remote_host": "other@perlmutter.nersc.gov"}),
                ("invalid-host", {"remote_host": "-oUnsafe"}),
                ("duplicate-1", {"case_id": "conflict"}),
                ("duplicate-2", {"case_id": "conflict"}),
            ):
                repo.upsert_entity(uid=uid, type="simulation", name=uid, status="running",
                                   path=f"/pscratch/{uid}", metadata={"case_id": uid, **fields})
                for parent in ("pool", self.project):
                    repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=parent)
        plan = resolve_plan(self.project, self.config, run_uid="case_a")
        pool, = plan.pools
        self.assertEqual([case.uid for case in pool.cases], ["case_a", "case_a2"])
        self.assertEqual((pool.required_count, plan.skipped), (1, 0))

    def test_refresh_run_uses_one_standalone_folder_or_pbs_job(self):
        with LiteRepository(self.db) as repo:
            for uid, host, job in (("selected", "perlmutter", "123"), ("other", "perlmutter", "234"),
                                   ("pbs", "polaris", "345.pbs"), ("other-pbs", "polaris", "456.pbs")):
                repo.upsert_entity(uid=uid, type="simulation", name=uid, status="running",
                                   path=f"/scratch/{uid}", metadata={"machine": host, "job_id": job})
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=self.project)
        for uid, source, target, unrelated, reading in (
            ("selected", "folders", "/scratch/selected", "/scratch/other",
             {"run_dir": "/scratch/selected", "job_id": "123", "job_state": "RUNNING",
              "evidence": "Slurm working directory"}),
            ("pbs", "polaris", "345.pbs", "456.pbs", {"job_id": "345.pbs", "job_state": "R"}),
        ):
            with self.subTest(source=source):
                result, ssh = self.refresh_run(uid, {
                    "observations": [dict(reading, status="RUNNING", observed_at=self.now.isoformat())],
                    "checked": 1, "skipped": 0,
                })
                self.assertEqual((result["source"], result["recorded"]), (source, 1))
                self.assertIn(target, ssh.call_args.kwargs["input"])
                self.assertNotIn(unrelated, ssh.call_args.kwargs["input"])

    def test_preview_and_apply_preserve_provenance_and_scope(self) -> None:
        plan = self.plan()
        before = self.db.read_bytes()
        result = preview_status_sync(plan, [self.remote(), self.remote("case_a2", status="PENDING"), self.remote("case_b")])
        self.assertEqual(before, self.db.read_bytes())
        self.assertEqual([("case_a", "SUCCESS")], [(item["uid"], item["status"]) for item in result["changes"]])
        self.assertEqual(2, result["recordable"])
        self.assertEqual(1, result["skipped"])

        applied = apply_status_sync(plan, result["preview"], config_dir=self.config)
        self.assertEqual((1, 2), (applied["applied"], applied["recorded"]))
        replay = apply_status_sync(plan, result["preview"], config_dir=self.config)
        self.assertEqual((0, 2), (replay["recorded"], replay["skipped"]))
        with LiteRepository(self.db) as repo:
            row = repo.get_entity("case_a")
            self.assertEqual("SUCCESS", row["status"])
            self.assertEqual("validated", row["scientific_status"])
            self.assertEqual("Original case description", row["description"])
            self.assertEqual("/pscratch/sd/t/test/gx/case_a", row["path"])
            metadata = json.loads(row["metadata_json"])
            self.assertEqual("workflow", metadata["origin"])
            self.assertEqual("DONE", metadata[STATUS_SYNC_OBSERVATION]["status"])
            self.assertIsNotNone(observation(metadata, status="SUCCESS"))
            self.assertIsNone(observation(metadata, status="PENDING"))
            self.assertEqual("outputs/history.nc", repo.artifacts_for_entity(row["id"])[0]["path"])
            self.assertIn("restarts_from", {link["relation_type"] for link in repo.incoming_relations(row["id"])})
            self.assertEqual("PENDING", repo.get_entity("case_b")["status"])

    def test_preview_skips_stale_ambiguous_or_unverifiable_statuses(self) -> None:
        plan = self.plan()
        for evidence in (
            [self.remote(status="UNKNOWN")],
            [self.remote(status="RUNNING")],
            [self.remote(status="RUNNING", job_id="123", job_state="RUNNING", status_at=None)],
            [self.remote(status="RUNNING", job_id="123", job_state="RUNNING",
                         status_at=(self.old - timedelta(minutes=1)).isoformat())],
            [self.remote(status_at=(self.old - timedelta(minutes=1)).isoformat())],
            [self.remote(run_dir="another-case")],
            [self.remote(), self.remote(status="ERROR")],
        ):
            with self.subTest(evidence=evidence):
                result = preview_status_sync(plan, evidence)
                self.assertIsNone(result["preview"])
                self.assertEqual(len(evidence), result["skipped"])
        running = preview_status_sync(plan, [self.remote(status="CLAIMED", job_id="123", job_state="RUNNING")])
        self.assertEqual("RUNNING", running["changes"][0]["status"])
        restarting = preview_status_sync(plan, [self.remote(status="RESTART")])
        self.assertEqual("RESTART", restarting["changes"][0]["status"])
        self.assertEqual("pending", run_state("RESTART"))

    def test_verified_job_change_preserves_the_old_checkpoint_only_in_history(self) -> None:
        with LiteRepository(self.db) as repo, repo.conn as conn:
            for case in ("case_a", "case_a2"):
                metadata = {"case_id": case, "scheduler": {"current_job_id": "111"}, "scheduler_job_id": "111",
                            "attempt_id": "A", "saved_step": 120, "checkpoint_path": "/old/restart"}
                conn.execute("UPDATE entity SET status='RUNNING', metadata_json=? WHERE uid=?",
                             (json.dumps(metadata), case))
        plan = self.plan()
        observations = [self.remote(case, status="RUNNING", job_id=job, job_state="RUNNING")
                        for case, job in (("case_a", "222"), ("case_a2", "111"))]
        result = preview_status_sync(plan, observations)
        self.assertEqual(result["changes"], [])
        applied = apply_status_sync(plan, result["preview"], config_dir=self.config)
        self.assertEqual(applied["recorded"], 2)
        with LiteRepository(self.db) as repo:
            row = repo.get_entity("case_a")
            changed = json.loads(row["metadata_json"])
            self.assertEqual(changed[STATUS_SYNC_OBSERVATION]["job_id"], "222")
            self.assertTrue({"attempt_id", "saved_step", "checkpoint_path", "scheduler_job_id"}.isdisjoint(changed))
            self.assertEqual(json.loads(repo.get_entity("case_a2")["metadata_json"])["saved_step"], 120)
            event, = repo.conn.execute("SELECT * FROM event WHERE event_type='checkpoint_superseded'")
            self.assertEqual(event["entity_id"], row["id"])
            previous = json.loads(event["metadata_json"])
            self.assertEqual((previous["job_id"], previous["saved_step"]), ("111", 120))
            self.assertEqual(repo.artifacts_for_entity(row["id"])[0]["path"], "outputs/history.nc")

    def test_terminal_check_without_job_retains_only_a_historical_id(self) -> None:
        with LiteRepository(self.db) as repo, repo.conn as conn:
            metadata = {"case_id": "case_a", "checkpoint_path": "/run/restart", "saved_step": 120,
                        STATUS_SYNC_OBSERVATION: {"local_status": "RUNNING", "job_id": "111",
                                                  "observed_at": self.old.isoformat()}}
            conn.execute("UPDATE entity SET status='RUNNING', metadata_json=? WHERE uid='case_a'",
                         (json.dumps(metadata),))
        plan = self.plan()
        result = preview_status_sync(plan, [self.remote()])
        applied = apply_status_sync(plan, result["preview"], config_dir=self.config)
        self.assertEqual(applied["recorded"], 1)
        with LiteRepository(self.db) as repo:
            row = repo.get_entity("case_a")
            metadata = json.loads(row["metadata_json"])
            self.assertIsNone(current_job_id(metadata, row["status"]))
            self.assertEqual(recorded_job_id(metadata, row["status"]), "111")
            self.assertEqual(metadata["saved_step"], 120)

    def test_apply_rechecks_concurrent_metadata_and_pool_membership(self) -> None:
        plan = self.plan()
        result = preview_status_sync(plan, [self.remote(), self.remote("case_a2")])
        with LiteRepository(self.db) as repo, repo.conn as conn:
            conn.execute("UPDATE entity SET metadata_json = ? WHERE uid = 'case_a'",
                         (json.dumps({"case_id": "case_a", "origin": "new record"}),))
            conn.execute(
                "DELETE FROM relation WHERE source_entity_id = ? AND target_entity_id = ? AND relation_type = 'member_of'",
                (repo.get_entity("case_a2")["id"], repo.get_entity("pool")["id"]),
            )
        applied = apply_status_sync(plan, result["preview"], config_dir=self.config)
        self.assertEqual((0, 2), (applied["recorded"], applied["skipped"]))
        with LiteRepository(self.db) as repo:
            for uid in ("case_a", "case_a2"):
                self.assertEqual("PENDING", repo.get_entity(uid)["status"])

    def test_older_local_observation_does_not_hide_a_newer_catalog_update(self) -> None:
        with LiteRepository(self.db) as repo, repo.conn as conn:
            conn.execute("UPDATE entity SET metadata_json = ? WHERE uid = 'case_a'", (json.dumps({
                "case_id": "case_a", "last_status_check_utc": (self.old - timedelta(hours=1)).isoformat(),
            }),))
        status_at = (self.old - timedelta(minutes=5)).isoformat()
        result = preview_status_sync(self.plan(), [self.remote(status_at=status_at)])
        self.assertIsNone(result["preview"])

    def test_folder_check_uses_active_project_paths_and_saves_only_reviewed_changes(self) -> None:
        with LiteRepository(self.db) as repo, repo.conn as conn:
            # A case can be checked without a registered remote pool database.
            conn.execute("DELETE FROM relation WHERE target_entity_id = ?", (repo.get_entity("pool")["id"],))
            conn.execute("UPDATE entity SET path = ? WHERE uid = 'case_a2'", (str(Path(self.pool_path).parent),))
            repo.add_artifact(entity_uid="case_a", kind="stdout_log", path="run.log")
        self.assertFalse(self.plan().pools)
        plan = resolve_plan(self.project, self.config, source="folders")
        self.assertEqual(["case_a"], [case.uid for case in plan.folders])
        directory = plan.folders[0].run_dir
        remote = {"run_dir": directory, "status": "SUCCESS", "observed_at": self.now.isoformat(),
                  "status_at": (self.now - timedelta(minutes=5)).isoformat(), "evidence": f"{directory}/run.log"}
        response = {"observations": [remote], "checked": 1, "skipped": 0}
        with patch("dlite.menubar.status_sync.connection_options", return_value=()), patch(
            "dlite.menubar.status_sync.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(response)),
        ) as ssh:
            result = run(SimpleNamespace(action="check", project_uid=self.project,
                                         config_dir=self.config, source="folders"))
        self.assertEqual("folders", result["source"])
        self.assertEqual((1, 1, 1), (result["checked"], result["recordable"], result["unverified"]))
        self.assertNotIn("def collect_folder_status(", ssh.call_args.kwargs["input"])
        self.assertNotIn("case_b", ssh.call_args.kwargs["input"])
        with LiteRepository(self.db) as repo:
            self.assertEqual("PENDING", repo.get_entity("case_a")["status"])
        with patch("dlite.menubar.status_sync.json.load", return_value=result):
            applied = run(SimpleNamespace(action="apply", project_uid=self.project,
                                          config_dir=self.config, source="database"))
        self.assertEqual(("folders", 1), (applied["source"], applied["applied"]))
        with LiteRepository(self.db) as repo:
            case = repo.get_entity("case_a")
            saved = json.loads(case["metadata_json"])[STATUS_SYNC_OBSERVATION]
            self.assertEqual(("SUCCESS", "folders", remote["evidence"]), (case["status"], saved["source"], saved["evidence"]))
            self.assertEqual("PENDING", repo.get_entity("case_b")["status"])

    def test_refresh_saves_shared_step_stop_without_overwriting_a_newer_observation(self) -> None:
        directory = str(Path(self.pool_path).parent)
        confirmed = (self.old - timedelta(minutes=5)).isoformat()
        with LiteRepository(self.db) as repo, repo.conn as conn:
            conn.execute("UPDATE entity SET status = 'RUNNING', path = ? WHERE uid IN ('case_a', 'case_a2')",
                         (directory,))
            conn.execute("UPDATE entity SET metadata_json = ? WHERE uid = 'case_a2'", (
                json.dumps({"case_id": "case_a2", "last_status_check_utc": confirmed}),
            ))
        observations = [
            {"run_dir": directory, "case_id": uid, "status": "INTERRUPTED",
             "started_at": (self.old - timedelta(hours=1)).isoformat(),
             "status_at": (self.old - timedelta(minutes=10)).isoformat(),
             "observed_at": self.now.isoformat(), "job_id": f"123.{number}", "job_state": "CANCELLED",
             "evidence": f"{directory}/pool_logs/{uid}.stderr"}
            for number, uid in enumerate(("case_a", "case_a2"))
        ]
        response = {"observations": observations, "checked": 2, "skipped": 0}
        with patch("dlite.menubar.status_sync.connection_options", return_value=()), patch(
            "dlite.menubar.status_sync.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(response)),
        ):
            result = run(SimpleNamespace(action="refresh", project_uid=self.project,
                                         config_dir=self.config, source="folders"))
        self.assertEqual((1, 1, 1), (result["applied"], result["recorded"], result["unverified"]))
        self.assertEqual(["case_a"], [change["uid"] for change in result["changes"]])
        self.assertNotIn("preview", result)
        with LiteRepository(self.db) as repo:
            self.assertEqual("INTERRUPTED", repo.get_entity("case_a")["status"])
            self.assertEqual("RUNNING", repo.get_entity("case_a2")["status"])

    def test_folder_refresh_saves_a_stop_from_exact_slurm_output_paths(self) -> None:
        pool_root = str(Path(self.pool_path).parent)
        directory = f"{pool_root}/case_a"
        stdout, stderr = f"{directory}/run.log", f"{directory}/run.err"
        claimed = self.old - timedelta(hours=1)
        started = claimed + timedelta(seconds=3)
        manifest = self.config / "pool_manifest.json"
        manifest.write_text(json.dumps({
            "schema_version": 1, "project_uid": self.project, "pool_uid": "pool", "remote_root": pool_root,
            "cases": [{"case_id": "case_a", "run_dir": directory, "stdout_log": stdout, "stderr_log": stderr}],
        }), encoding="utf-8")
        with LiteRepository(self.db) as repo, repo.conn as conn:
            repo.add_artifact(entity_uid="pool", kind="pool_manifest", path=str(manifest))
            conn.execute("UPDATE entity SET status = 'RUNNING', metadata_json = ? WHERE uid = 'case_a'", (
                json.dumps({"case_id": "case_a", "started_at": claimed.isoformat()}),
            ))
        plan = resolve_plan(self.project, self.config, source="folders")
        self.assertEqual((stdout, stderr), (plan.folders[0].stdout_log, plan.folders[0].stderr_log))
        observation = {"run_dir": directory, "status": "INTERRUPTED", "started_at": started.isoformat(),
                       "status_at": (self.now - timedelta(minutes=5)).isoformat(), "observed_at": self.now.isoformat(),
                       "job_id": "123.2", "job_state": "CANCELLED", "evidence_kind": "slurm_log_paths",
                       "evidence": stdout, "stderr_log": stderr}
        conflict = {**observation, "stderr_log": f"{pool_root}/case_a2/run.err"}
        self.assertIsNone(preview_status_sync(plan, [conflict])["preview"])
        response = {"observations": [observation], "checked": 2, "skipped": 1}
        with patch("dlite.menubar.status_sync.connection_options", return_value=()), patch(
            "dlite.menubar.status_sync.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(response)),
        ):
            result = run(SimpleNamespace(action="refresh", project_uid=self.project,
                                         config_dir=self.config, source="folders"))
        self.assertEqual(["case_a"], [change["uid"] for change in result["changes"]])
        with LiteRepository(self.db) as repo:
            row = repo.get_entity("case_a")
            evidence = json.loads(row["metadata_json"])[STATUS_SYNC_OBSERVATION]
            self.assertEqual(("INTERRUPTED", "slurm_log_paths", stderr),
                             (row["status"], evidence["evidence_kind"], evidence["stderr_log"]))

    def test_polaris_refresh_saves_verified_job_and_leaves_expired_and_previous_jobs_unverified(self) -> None:
        current, expired, previous = (f"{number}.polaris-pbs-01.example" for number in (123, 456, 789))
        earlier_observation = (self.old - timedelta(hours=1)).isoformat()
        with LiteRepository(self.db) as repo, repo.conn as conn:
            for uid, scheduler in (("case_a", {"current_job_id": current, "checked_at": earlier_observation}),
                                   ("case_a2", {"current_job_id": expired}),
                                   ("case_b", {"last_job_id": previous})):
                metadata = {"machine": "polaris", "scheduler": scheduler}
                conn.execute("UPDATE entity SET status = 'running_from_pbs', metadata_json = ? WHERE uid = ?",
                             (json.dumps(metadata), uid))
            repo.add_relation(source_uid="case_b", relation_type="member_of", target_uid=self.project)
        end = (self.old - timedelta(minutes=15)).isoformat()
        reply = {"observations": [{"job_id": current, "job_state": "F", "status": "SUCCESS", "exit_code": 0,
                                  "status_at": end, "observed_at": self.now.isoformat()}], "checked": 2, "skipped": 1}
        with patch("dlite.menubar.status_sync.connection_options", return_value=()), patch(
            "dlite.menubar.status_sync.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(reply)),
        ) as ssh:
            result = run(SimpleNamespace(action="refresh", project_uid=self.project,
                                         config_dir=self.config, source="polaris"))
        self.assertEqual((1, 2), (result["applied"], result["unverified"]))
        self.assertNotIn(previous, ssh.call_args.kwargs["input"])
        self.assertIn("polaris.alcf.anl.gov", ssh.call_args.args[0])
        with LiteRepository(self.db) as repo:
            row = repo.get_entity("case_a")
            evidence = json.loads(row["metadata_json"])[STATUS_SYNC_OBSERVATION]
            self.assertEqual(("SUCCESS", "polaris", current), (row["status"], evidence["source"], evidence["job_id"]))
            for uid in ("case_a2", "case_b"):
                self.assertEqual("running_from_pbs", repo.get_entity(uid)["status"])


if __name__ == "__main__":
    unittest.main()
