import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from datamak_lite.core.repository import LiteRepository
from datamak_lite.core.user_config import save_user_index
from datamak_lite.menubar.run_review import save_pool_review, save_run_review
from datamak_lite.menubar.snapshot import (
    ReadOnlyRepository, project_details, local_snapshot, object_json, review_version, run_presentation, run_state,
)


class CompletedProjectTests(unittest.TestCase):
    def test_project_rollup_counts_explicitly_resolved_runs_without_changing_status(self):
        with TemporaryDirectory() as temp:
            database = Path(temp) / "project.sqlite"
            entries = {
                "success": ("SUCCESS", {}),
                "failure": ("CRASHED", {"status_disposition": "accepted_failure"}),
                "deferred": ("PENDING", {"status_disposition": "put_aside"}),
            }
            with LiteRepository(database) as repo:
                repo.upsert_entity(uid="project", type="project", name="Project")
                for uid, (status, metadata) in entries.items():
                    repo.upsert_entity(uid=uid, type="simulation", name=uid, status=status, metadata=metadata)
                    repo.add_relation(source_uid=uid, relation_type="member_of", target_uid="project")

            def snapshot():
                with ReadOnlyRepository(database) as repo:
                    rows = repo.list_entities(project_uid="project")
                    metadata = {row["id"]: object_json(row["metadata_json"]) for row in rows}
                    view, _ = project_details({"uid": "project"}, rows, metadata, datetime.now(timezone.utc), repo)
                    return view

            view = snapshot()
            self.assertEqual(("completed", 3, 0), (view["state"], view["completed"], view["attention"]))
            runs = {run["uid"]: run for run in view["simulations"]}
            self.assertEqual(("CRASHED", "completed", "accepted_failure"),
                             tuple(runs["failure"][key] for key in ("status", "state", "disposition")))
            self.assertEqual("attention", run_state(runs["failure"]["status"]))

            with LiteRepository(database) as repo:
                repo.upsert_entity(uid="failure", type="simulation", name="failure", status="CRASHED")
                repo.upsert_entity(uid="deferred", type="simulation", name="deferred", status="queued_from_pbs",
                                   metadata={"status_disposition": "put_aside"})
            view = snapshot()
            self.assertEqual(("pending", 1, 1, 1),
                             (view["state"], view["completed"], view["pending"], view["attention"]))


class SimulationReviewTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / "project.sqlite"
        self.config = Path(temp.name) / "config"
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.old = (self.now - timedelta(days=2)).isoformat()
        save_user_index({"schema_version": 1, "projects": [
            {"uid": "project", "database": str(self.database)},
        ]}, self.config)

        with LiteRepository(self.database) as repo:
            for uid in ("project", "neighbor"):
                repo.upsert_entity(uid=uid, type="project", name=uid)
            cases = {
                "failed": ("CRASHED", {}, "project"),
                "stale": ("queued_from_pbs", {"machine": "Polaris", "pbs_job_id": "123.test",
                                            "checked_at": self.old}, "project"),
                "success": ("SUCCESS", {}, "project"),
                "neighbor_run": ("CRASHED", {}, "neighbor"),
            }
            for uid, (status, metadata, project) in cases.items():
                repo.upsert_entity(uid=uid, type="simulation", name=uid, status=status,
                                   metadata={**metadata, "source": "fixture"})
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=project)

    def row(self, uid):
        with ReadOnlyRepository(self.database.resolve()) as repo:
            return repo.get_entity(uid)

    def save(self, uid, decision, *, version=None):
        save_run_review("project", uid, str(self.database), version or review_version(self.row(uid)),
                        decision, "Old debug attempt", config_dir=self.config)

    def snapshot(self):
        with ReadOnlyRepository(self.database.resolve()) as repo:
            rows = repo.list_entities(project_uid="project")
            info = {row["id"]: object_json(row["metadata_json"]) for row in rows}
            return project_details({"uid": "project"}, rows, info, self.now, repo)

    def test_dismissal_keeps_status_and_reopen_restores_review(self):
        before = self.row("failed")
        self.save("failed", "accepted_failure")
        after = self.row("failed")
        self.assertEqual((before["status"], before["updated_at"]), (after["status"], after["updated_at"]))
        project, _ = self.snapshot()
        self.assertEqual((1, 1, 0), (project["successful"], project["dismissed"], project["attention"]))
        failed = next(item for item in project["simulations"] if item["uid"] == "failed")
        self.assertEqual("Old debug attempt", failed["review_note"])
        self.assertTrue(failed["can_reopen"])
        self.save("failed", "reopen")
        project, _ = self.snapshot()
        self.assertEqual((1, 0, 1), (project["successful"], project["dismissed"], project["attention"]))
        self.assertEqual("fixture", object_json(self.row("failed")["metadata_json"])["source"])

    def test_stale_activity_dismissal_and_new_scheduler_evidence(self):
        project, _ = self.snapshot()
        self.assertEqual((1, 1), (project["stale"], project["pending"]))
        self.save("stale", "put_aside")
        self.save("failed", "accepted_failure")
        project, alert = self.snapshot()
        self.assertEqual(("completed", 1, 2, 0), (project["state"], project["successful"],
                                                    project["dismissed"], project["stale"]))
        self.assertIsNone(alert)
        self.assertEqual("completed", local_snapshot(self.now, self.config)["projects"][0]["state"])
        row = self.row("stale")
        metadata = object_json(row["metadata_json"])
        self.assertEqual("queued_from_pbs", row["status"])
        self.assertEqual(("pending", None), run_presentation(row["status"], {
            **metadata, "checked_at": (self.now + timedelta(minutes=1)).isoformat(),
        }))
        self.assertEqual(("pending", None), run_presentation(row["status"], {**metadata, "pbs_job_id": "999.test"}))

    def test_rejects_scope_mismatch_changed_rows_and_fresh_active_status(self):
        with self.assertRaisesRegex(ValueError, "changed"):
            self.save("neighbor_run", "put_aside")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.save("failed", "put_aside", version="stale")
        with self.assertRaisesRegex(ValueError, "already completed"):
            self.save("success", "put_aside")
        with LiteRepository(self.database) as repo:
            row = repo.get_entity("stale")
            metadata = object_json(row["metadata_json"])
            metadata["checked_at"] = self.now.isoformat()
            with repo.conn:
                repo.conn.execute("UPDATE entity SET metadata_json = ? WHERE uid = 'stale'", (json.dumps(metadata),))
        with self.assertRaisesRegex(ValueError, "current recorded activity"):
            self.save("stale", "put_aside")

    def make_shared_pool(self):
        with LiteRepository(self.database) as repo:
            repo.upsert_entity(uid="pool", type="simulation_pool", name="Shear scan",
                               description="Compare three shear values.", metadata={"code": "GX"})
            for project in ("project", "neighbor"):
                repo.add_relation(source_uid="pool", relation_type="member_of", target_uid=project)
            repo.upsert_entity(uid="active", type="simulation", name="Active", status="RUNNING",
                               metadata={"machine": "Perlmutter", "checked_at": self.now.isoformat()})
            repo.add_relation(source_uid="active", relation_type="member_of", target_uid="project")
            repo.upsert_entity(uid="individual", type="simulation", name="Individual", status="CRASHED")
            repo.add_relation(source_uid="individual", relation_type="member_of", target_uid="project")
            for uid in ("failed", "stale", "success", "active", "neighbor_run"):
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid="pool")

    def test_pool_groups_and_dismissal_use_project_membership(self):
        self.make_shared_pool()
        project, _ = self.snapshot()
        group, = project["pool_groups"]
        self.assertEqual("Compare three shear values.", group["goal"])
        self.assertEqual({"failed", "stale", "active", "success"}, set(group["member_uids"]))
        self.assertEqual({"individual"}, {run["uid"] for run in project["simulations"]} - set(group["member_uids"]))
        count = save_pool_review("project", "pool", str(self.database), group["review_version"],
                                 "put_aside", "Close old scan attempts", config_dir=self.config)
        self.assertEqual(2, count)
        for uid, expected in (("failed", "CRASHED"), ("stale", "queued_from_pbs")):
            row = self.row(uid)
            self.assertEqual(expected, row["status"])
            self.assertEqual("put_aside", object_json(row["metadata_json"])["status_disposition"])
        for uid in ("active", "success", "individual", "neighbor_run", "pool"):
            self.assertNotIn("status_disposition", object_json(self.row(uid)["metadata_json"]))
        project, _ = self.snapshot()
        self.assertEqual((1, 2), (project["successful"], project["dismissed"]))

    def test_pool_dismissal_rejects_a_membership_change_atomically(self):
        self.make_shared_pool()
        project, _ = self.snapshot()
        group, = project["pool_groups"]
        with LiteRepository(self.database) as repo:
            repo.add_relation(source_uid="individual", relation_type="member_of", target_uid="pool")
        with self.assertRaisesRegex(ValueError, "membership or status changed"):
            save_pool_review("project", "pool", str(self.database), group["review_version"],
                             "put_aside", "", config_dir=self.config)
        for uid in ("failed", "stale", "individual"):
            self.assertNotIn("status_disposition", object_json(self.row(uid)["metadata_json"]))
