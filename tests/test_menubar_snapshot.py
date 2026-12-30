import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dlite.core.repository import LiteRepository
from dlite.core.timing_evidence import TimingEvidence, record_timing
from dlite.core.user_config import register_project_profile, save_user_index
from dlite.menubar.run_review import save_pool_review, save_run_review
from dlite.menubar.status_sync_plan import CaseSync, poll_eligible
from dlite.menubar.snapshot import (
    ReadOnlyRepository, project_details, local_snapshot, object_json, review_version, run_presentation, run_state,
)


class ProjectCatalogTests(unittest.TestCase):
    def test_storage_discovers_catalog_hosts_offline(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "catalog.sqlite"
            save_user_index({"schema_version": 1, "projects": [
                {"uid": "project", "database": str(database)},
            ]}, root)
            with LiteRepository(database) as repo:
                repo.upsert_entity(uid="project", type="project", name="Project")
                repo.upsert_entity(uid="pool", type="pool", name="Pool")
                repo.add_relation(source_uid="pool", relation_type="member_of", target_uid="project")
                for uid, path, metadata in (
                    ("flux", "ssh://flux/work/a", {}),
                    ("duplicate", "user@FLUX.pppl.gov:/work/a/", {}),
                    ("metadata", "/work/b", {"remote_host": "flux"}),
                    ("other", "ssh://user@login.example.org/work/a", {}),
                    ("known", "/pscratch/example", {}),
                    ("local", "/Users/me/work", {"host": "laptop"}),
                    ("loopback", "ssh://localhost/work/a", {}),
                    ("url", "https://example.org/work/a", {}),
                    ("file", "file:///work/a", {}),
                ):
                    repo.upsert_entity(uid=uid, type="simulation", name=uid, path=path,
                                       status="running" if uid == "flux" else "completed", metadata=metadata)
                    repo.add_relation(source_uid=uid, relation_type="member_of", target_uid="project")
                repo.add_relation(source_uid="flux", relation_type="member_of", target_uid="pool")

            with patch("subprocess.Popen") as process, patch("socket.socket.connect") as connect:
                snapshot = local_snapshot(datetime.now(timezone.utc), root)
                process.assert_not_called()
                connect.assert_not_called()
            self.assertEqual(snapshot["alerts"], [])
            machines = {item["id"]: item for item in snapshot["machines"]}
            self.assertEqual({host: item["remote_runs"] for host, item in machines.items()},
                             {"flux": 2, "login.example.org": 1, "perlmutter": 1})
            self.assertEqual({item["path"] for item in machines["flux"]["storage"]}, {"/work/a", "/work/b"})
            self.assertIsNone(machines["flux"]["quota_used_bytes"])
            self.assertEqual(machines["flux"]["name"], "Flux")
            project, = snapshot["projects"]
            self.assertEqual(set(project["machines"]), {"Flux", "login.example.org", "Perlmutter"})
            self.assertEqual(project["pool_groups"][0]["machines"], ["Flux"])
            run = next(item for item in project["simulations"] if item["uid"] == "flux")
            self.assertEqual(run["details"]["machine"], "Flux")
            self.assertFalse(run["can_dismiss"])

    def test_catalog_groups_emails_and_uses_record_dates_across_categories(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "catalog.sqlite"
            save_user_index({"schema_version": 1, "projects": [
                {"uid": "project", "database": str(database)},
            ]}, root)
            with LiteRepository(database) as repo:
                repo.upsert_entity(uid="project", type="project", name="Project")
                for uid, kind, metadata in (
                    ("archived", "archived_email", {"sent_at_as_recorded": "Fri, 20 Nov 2026 05:41:45 +0100"}),
                    ("email", "email", {"sent_at": "2026-12-14T15:58:04-05:00"}),
                    ("undated_email", "archived_email", {"sent_at_as_recorded": "Unknown"}),
                    ("paper", "paper", {"recorded_at": "2026-12-01T18:00:00Z"}),
                    ("figure", "figure", {}),
                ):
                    repo.upsert_entity(uid=uid, type=kind, name=uid, metadata=metadata)
                    repo.add_relation(source_uid=uid, relation_type="member_of", target_uid="project")
                repo.conn.execute("UPDATE entity SET created_at='2026-12-15 03:24:49'")
                repo.conn.commit()

            project, = local_snapshot(datetime.now(timezone.utc), root)["projects"]
            catalog = {item["uid"]: item for item in project["catalog"]}
            self.assertEqual({item["uid"] for item in catalog.values() if item["category"] == "Emails"},
                             {"archived", "email", "undated_email"})
            self.assertEqual(catalog["archived"]["recorded_at"], "2026-11-20T04:41:45Z")
            self.assertEqual(catalog["email"]["recorded_at"], "2026-12-14T20:58:04Z")
            self.assertEqual(catalog["undated_email"]["recorded_at"], "2026-12-15T03:24:49Z")
            self.assertEqual(catalog["paper"]["recorded_at"], "2026-12-01T18:00:00Z")
            self.assertEqual(catalog["figure"]["recorded_at"], "2026-12-15T03:24:49Z")

    def test_catalog_groups_code_development_and_preserves_change_stages(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "development.sqlite"
            save_user_index({"schema_version": 1, "projects": [
                {"uid": "project", "database": str(database)},
            ]}, root)
            stages = ("idea", "implemented", "tested", "production", "retired")
            with LiteRepository(database) as repo:
                repo.upsert_entity(uid="project", type="project", name="Code")
                for uid, kind, status in (
                    ("component", "development_component", "active"),
                    ("verification", "development_verification", "success"),
                    *((stage, "development_change", stage) for stage in stages),
                    ("unclassified", "unknown_kind", "active"),
                ):
                    metadata = {"recorded_at": "2026-12-03T09:30:00-05:00"} if uid == "idea" else None
                    repo.upsert_entity(uid=uid, type=kind, name=uid, status=status, metadata=metadata)
                    repo.add_relation(source_uid=uid, relation_type="member_of", target_uid="project")
                repo.conn.execute(
                    "UPDATE entity SET created_at='2026-12-15 03:24:49', updated_at='2026-12-16 10:00:00'"
                )
                repo.conn.commit()

            project, = local_snapshot(datetime.now(timezone.utc), root)["projects"]
            catalog = {item["uid"]: item for item in project["catalog"]}
            self.assertEqual(
                {uid for uid, item in catalog.items() if item["category"] == "Code development"},
                {*stages, "component", "verification"},
            )
            self.assertEqual([catalog[stage]["status"] for stage in stages], list(stages))
            self.assertEqual(catalog["idea"]["recorded_at"], "2026-12-03T14:30:00Z")
            self.assertEqual(catalog["verification"]["recorded_at"], "2026-12-15T03:24:49Z")
            self.assertEqual(catalog["unclassified"]["category"], "Other records")

    def test_projects_keep_their_identity_with_empty_or_unavailable_catalogs(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "catalog.sqlite"
            with LiteRepository(database) as repo:
                repo.upsert_entity(uid="linked", type="project", name="Digital Twin")
                repo.upsert_entity(uid="ordinary", type="project", name="Treasurer research")
            for uid, path, labels in (
                ("linked", database, {"project_type": "datamak_database"}),
                ("treasury", root / "offline.sqlite", {"activity_kind": "treasurer", "visibility": "private"}),
                ("ordinary", database, {}),
            ):
                profile = root / f"{uid}.json"
                profile.write_text(json.dumps({"project_uid": uid, "database": str(path), **labels}))
                register_project_profile(profile, config_dir=root)
            projects = {p["uid"]: p for p in local_snapshot(datetime.now(timezone.utc), root)["projects"]}
            self.assertTrue(projects["linked"]["is_datamak_database"])
            self.assertEqual(projects["linked"]["simulations"], [])
            self.assertTrue(projects["treasury"]["is_treasurer"])
            self.assertTrue(projects["treasury"]["is_private"])
            self.assertEqual(projects["treasury"]["state"], "unavailable")
            self.assertFalse(projects["ordinary"]["is_treasurer"])
            self.assertFalse(projects["ordinary"]["is_datamak_database"])

    def test_catalog_scopes_listing_and_follows_downstream_results(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "catalog.sqlite"
            save_user_index({"schema_version": 1, "projects": [
                {"uid": uid, "database": str(database)} for uid in ("first", "second")
            ]}, root)
            with LiteRepository(database) as repo:
                for uid in ("first", "second"):
                    repo.upsert_entity(uid=uid, type="project", name=uid)
                for uid, kind, project in (
                    ("run", "simulation", "first"), ("history", "history_file", "first"),
                    ("analysis", "analysis", "first"), ("figure", "figure", "first"),
                    ("slides", "presentation", "first"), ("other_run", "simulation", "second"),
                    ("unrelated", "figure", "second"),
                ):
                    repo.upsert_entity(uid=uid, type=kind, name=uid)
                    repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=project)
                for source, relation, target in (
                    ("run", "produces", "history"), ("analysis", "uses_history", "history"),
                    ("figure", "plots", "analysis"), ("slides", "uses_figure", "figure"),
                    ("analysis", "uses_input", "figure"), ("other_run", "uses_history", "history"),
                    ("unrelated", "plots", "other_run"),
                ):
                    repo.add_relation(source_uid=source, relation_type=relation, target_uid=target)
                repo.add_artifact(entity_uid="figure", kind="figure_png", path=str(root / "figure.png"))
                repo.conn.execute("UPDATE entity SET updated_at='2026-12-08 00:00:00'")
                repo.conn.execute("UPDATE entity SET created_at='2026-12-07 12:34:56', "
                                  "updated_at='2026-12-08 12:34:56' WHERE uid='run'")
                repo.conn.execute("UPDATE entity SET updated_at='2026-12-09 00:00:00' WHERE uid='figure'")
                repo.conn.execute("UPDATE entity SET updated_at='2026-12-10 00:00:00' WHERE uid='unrelated'")
                repo.conn.commit()

            projects = {p["uid"]: p for p in local_snapshot(datetime.now(timezone.utc), root)["projects"]}
            self.assertEqual(projects["first"]["updated_at"], "2026-12-09T00:00:00Z")
            self.assertEqual(projects["second"]["updated_at"], "2026-12-10T00:00:00Z")
            catalog = {item["uid"]: item for item in projects["first"]["catalog"]}
            self.assertEqual(set(catalog), {"history", "analysis", "figure", "slides"})
            self.assertEqual(catalog["figure"]["category"], "Figures")
            self.assertEqual(catalog["figure"]["files"][0]["path"], str(root / "figure.png"))
            self.assertEqual(catalog["slides"]["category"], "Slides & presentations")
            run, = projects["first"]["simulations"]
            self.assertEqual(run["details"]["related_uids"], ["analysis", "figure", "slides"])
            self.assertEqual(run["details"]["updated_at"], "2026-12-08T12:34:56Z")
            self.assertIsNone(run["details"]["activity_at"])
            self.assertIsNone(run["details"]["observed_at"])


class DatabaseSizeTests(unittest.TestCase):
    def test_snapshot_counts_shared_database_once_and_includes_active_wal(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            shared = root / "shared.sqlite"
            alias = root / "alias.sqlite"
            alias.symlink_to(shared)
            separate = root / "separate.sqlite"
            config = root / "config"
            save_user_index({"schema_version": 1, "projects": [
                {"uid": "first", "database": str(shared)},
                {"uid": "second", "database": str(alias)},
                {"uid": "third", "database": str(separate)},
                {"uid": "missing", "database": str(root / "missing.sqlite")},
            ]}, config)

            with LiteRepository(separate) as repo:
                repo.upsert_entity(uid="third", type="project", name="Third")
            with LiteRepository(shared) as repo:
                repo.conn.execute("PRAGMA journal_mode=WAL")
                repo.upsert_entity(uid="first", type="project", name="First")
                repo.upsert_entity(uid="second", type="project", name="Second")
                repo.conn.commit()
                shared_bytes = sum((root / name).stat().st_size for name in (
                    "shared.sqlite", "shared.sqlite-wal", "shared.sqlite-shm",
                ))
                snapshot = local_snapshot(datetime.now(timezone.utc), config)

            separate_bytes = separate.stat().st_size
            self.assertEqual(snapshot["database_bytes"], shared_bytes + separate_bytes)
            projects = {project["uid"]: project for project in snapshot["projects"]}
            for uid in ("first", "second"):
                self.assertEqual(projects[uid]["database_bytes"], shared_bytes)
                self.assertTrue(projects[uid]["database_shared"])
            self.assertEqual(projects["third"]["database_bytes"], separate_bytes)
            self.assertFalse(projects["third"]["database_shared"])
            self.assertIsNone(projects["missing"]["database_bytes"])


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

    def test_historical_job_hints_do_not_reopen_new_or_legacy_reviews(self):
        self.save("failed", "accepted_failure")
        metadata = object_json(self.row("failed")["metadata_json"])
        review = metadata["status_review"]
        self.assertIsNone(review["current_job_id"])
        legacy = {key: value for key, value in review.items() if key != "current_job_id"}
        for saved in (review, legacy, {**legacy, "job_id": "old"}):
            for history in ({"last_slurm_job_id": "999"}, {"scheduler": {"last_job_id": "222.server"}},
                            {"remote_status_sync": {"last_job_id": "333"}}, {}):
                with self.subTest(saved=saved, history=history):
                    info = {**metadata, **history, "status_review": saved}
                    self.assertEqual(run_presentation("CRASHED", info), ("completed", "accepted_failure"))
                    self.assertEqual(run_presentation("CRASHED", {**info, "pbs_job_id": "123.server"}),
                                     ("attention", None))

    def test_previous_attempt_cannot_undo_dismissal_or_resume_polling(self):
        sync = {"local_status": "running", "attempt": 1, "observed_at": self.now.isoformat(), "job_id": "A"}
        with LiteRepository(self.database) as repo:
            repo.upsert_entity(uid="stale", type="simulation", name="Retry", status="running", metadata={
                "machine": "aurora", "attempt_id": "2", "job_id": "B", "remote_status_sync": sync,
            })
        with patch("dlite.menubar.run_review.datetime") as clock:
            clock.now.return_value = self.now - timedelta(minutes=10)
            self.save("stale", "put_aside")
        project, _ = self.snapshot()
        self.assertEqual(project["dismissed"], 1)
        row = self.row("stale")
        case = CaseSync("stale", None, None, row["status"], row["updated_at"], row["metadata_json"])
        self.assertFalse(poll_eligible(case, "database"))
        info = object_json(row["metadata_json"])
        self.assertEqual(info["status_review"]["current_job_id"], "B")
        self.assertEqual(info["remote_status_sync"], sync)
        info["remote_status_sync"].update(attempt=2, job_id="B")
        self.assertEqual(run_presentation("running", info), ("running", None))

    def test_worker_timestamp_after_dismissal_does_not_resume_polling(self):
        with patch("dlite.menubar.run_review.datetime") as clock:
            clock.now.return_value = self.now - timedelta(hours=1)
            self.save("stale", "put_aside")
            self.save("failed", "accepted_failure")
        with LiteRepository(self.database) as repo, repo.conn as conn:
            conn.execute("BEGIN IMMEDIATE")
            for uid in ("stale", "failed"):
                record_timing(conn, repo.get_entity(uid),
                              TimingEvidence("worker_check", "pool.db", observed_at=self.now.isoformat()))
        project, = local_snapshot(self.now, self.config)["projects"]
        self.assertEqual((project["state"], project["dismissed"]), ("completed", 2))
        for run in project["simulations"]:
            if run["uid"] in ("stale", "failed"):
                self.assertTrue(run["can_reopen"])
                self.assertEqual(run["details"]["observed_at"], self.now.isoformat().replace("+00:00", "Z"))
                row = self.row(run["uid"])
                case = CaseSync(run["uid"], None, None, row["status"], row["updated_at"], row["metadata_json"])
                self.assertFalse(poll_eligible(case, "database"))

    def test_review_records_current_identity_separately_from_historical_display(self):
        with LiteRepository(self.database) as repo:
            repo.upsert_entity(uid="failed", type="simulation", name="Failed", status="CRASHED",
                               metadata={"last_slurm_job_id": "999"})
        self.save("failed", "put_aside")
        info = object_json(self.row("failed")["metadata_json"])
        review = info["status_review"]
        self.assertEqual((review["job_id"], review["current_job_id"]), ("999", None))
        self.assertEqual(run_presentation("CRASHED", info), ("completed", "put_aside"))
        self.assertEqual(run_presentation("CRASHED", {**info, "job_id": "999"}), ("attention", None))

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
        self.assertEqual((1, 1), (group["crashed_count"], group["failed_count"]))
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
        group, = project["pool_groups"]
        self.assertEqual((0, 0), (group["crashed_count"], group["failed_count"]))

    def test_pool_badges_use_the_displayed_check_time_and_full_visible_counts(self):
        self.make_shared_pool()
        with LiteRepository(self.database) as repo:
            repo.upsert_entity(uid="stale", name="stale", type="simulation", status="RUNNING",
                               metadata={"machine": "Polaris", "remote_status_checked_at": self.now.isoformat()})
        project = next(p for p in local_snapshot(self.now, self.config)["projects"] if p["uid"] == "project")
        group, = project["pool_groups"]
        summary = group["summary"]
        self.assertEqual(summary["counts"], {"CRASHED": 1, "RUNNING": 2, "SUCCESS": 1})
        self.assertEqual(summary["machines"], ["perlmutter", "polaris"])
        self.assertEqual(summary["codes"], ["GX"])
        self.assertEqual((summary["derived_status"], summary["stale_count"]), ("running", 0))
        self.assertEqual(project["stale"], 0)
        run = next(r for r in project["simulations"] if r["uid"] == "stale")
        self.assertEqual(run["badge"], {"state": "running", "title": None})
        self.assertFalse(run["can_dismiss"])
        with self.assertRaisesRegex(ValueError, "current recorded activity"):
            self.save("stale", "put_aside", version=run["review_version"])
        count = save_pool_review("project", "pool", str(self.database), group["review_version"],
                                 "accepted_failure", "", config_dir=self.config)
        self.assertEqual(count, 1)
        self.assertNotIn("status_disposition", object_json(self.row("stale")["metadata_json"]))

    def test_worker_check_after_preview_blocks_single_and_pool_dismissal(self):
        self.make_shared_pool()
        project, = local_snapshot(self.now, self.config)["projects"]
        group, = project["pool_groups"]
        run = next(r for r in project["simulations"] if r["uid"] == "stale")
        self.assertTrue(run["can_dismiss"])
        with LiteRepository(self.database) as repo, repo.conn as conn:
            conn.execute("BEGIN IMMEDIATE")
            record_timing(conn, repo.get_entity("stale"),
                          TimingEvidence("worker_check", "pool.db", observed_at=self.now.isoformat()))

        self.assertEqual(run["review_version"], review_version(self.row("stale")))
        with self.assertRaisesRegex(ValueError, "current recorded activity"):
            self.save("stale", "accepted_failure", version=run["review_version"])
        with self.assertRaisesRegex(ValueError, "membership or status changed"):
            save_pool_review("project", "pool", str(self.database), group["review_version"],
                             "put_aside", "", config_dir=self.config)
        self.assertNotIn("status_disposition", object_json(self.row("failed")["metadata_json"]))

        refreshed, = local_snapshot(self.now, self.config)["projects"]
        queued = next(r for r in refreshed["simulations"] if r["uid"] == "stale")
        self.assertFalse(queued["stale_activity"])
        self.assertFalse(queued["can_dismiss"])
        fresh_group, = refreshed["pool_groups"]
        count = save_pool_review("project", "pool", str(self.database), fresh_group["review_version"],
                                 "put_aside", "", config_dir=self.config)
        self.assertEqual(count, 1)
        self.assertNotIn("status_disposition", object_json(self.row("stale")["metadata_json"]))
        self.assertEqual(object_json(self.row("failed")["metadata_json"])["status_disposition"], "put_aside")

    def test_recent_output_without_a_status_check_keeps_stale_run_eligible(self):
        with LiteRepository(self.database) as repo, repo.conn as conn:
            conn.execute("BEGIN IMMEDIATE")
            record_timing(conn, repo.get_entity("stale"),
                          TimingEvidence("log", "run.log", activity_at=self.now.isoformat()))
        project, = local_snapshot(self.now, self.config)["projects"]
        run = next(r for r in project["simulations"] if r["uid"] == "stale")
        self.assertTrue(run["stale_activity"])
        self.assertTrue(run["can_dismiss"])
        self.save("stale", "put_aside", version=run["review_version"])

    def test_pool_machines_use_recorded_location_or_linked_runs(self):
        self.make_shared_pool()
        project, _ = self.snapshot()
        group, = project["pool_groups"]
        self.assertEqual(["Perlmutter", "Polaris"], group["machines"])

        with LiteRepository(self.database) as repo:
            repo.upsert_entity(uid="pool", type="simulation_pool", name="Shear scan",
                               metadata={"code": "GX", "machine": "aurora"})
            repo.upsert_entity(uid="replay", type="pool", name="Replay scan",
                               metadata={"code": "GX-R", "machine": "polaris"})
            repo.add_relation(source_uid="replay", relation_type="member_of", target_uid="project")
        project, _ = self.snapshot()
        group, = project["pool_groups"]
        self.assertEqual(["Aurora"], group["machines"])
        replay, = project["simulation_pools"]
        self.assertEqual(["Polaris"], replay["machines"])

    def test_simulation_machine_falls_back_to_one_project_pool(self):
        with LiteRepository(self.database) as repo:
            for uid, metadata in (("first", {"target_machine": "FLUX.pppl.gov", "machine": "device"}),
                                  ("second", {"ssh_host": "user@login.example.org"})):
                repo.upsert_entity(uid=uid, type="simulation_pool", name=uid, metadata=metadata)
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid="project")
            for uid in ("failed", "success", "stale"):
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid="first")
            repo.add_relation(source_uid="success", relation_type="member_of", target_uid="second")
            for key in ("parent_pool_uid", "pool_uid"):
                repo.upsert_entity(uid=key, type="simulation", name=key, metadata={key: "second"})
                repo.add_relation(source_uid=key, relation_type="member_of", target_uid="project")
        project, = local_snapshot(self.now, self.config)["projects"]
        details = {item["uid"]: item["details"] for item in project["simulations"]}
        self.assertEqual((details["failed"]["machine_id"], details["failed"]["machine"]), ("flux", "Flux"))
        self.assertEqual(details["stale"]["machine_id"], "polaris")
        self.assertIsNone(details["success"]["machine_id"])
        for key in ("parent_pool_uid", "pool_uid"):
            self.assertEqual(details[key]["machine_id"], "login.example.org")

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
