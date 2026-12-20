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
                metadata = {"case_id": case, "scheduler": {"current_job_id": "111"},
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
            self.assertTrue({"attempt_id", "saved_step", "checkpoint_path"}.isdisjoint(changed))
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
        self.assertIn("collect_folder_status", ssh.call_args.kwargs["input"])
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
