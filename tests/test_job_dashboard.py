"""Mac scheduler snapshots, project joins and cache boundaries."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dlite.core.hpc_history import list_folders, save_history
from dlite.core.job_dashboard import refresh_jobs
from dlite.core.repository import LiteRepository
from dlite.core.user_config import save_user_index
from dlite.menubar.snapshot import local_snapshot


class DashboardTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.db = self.home / "project.sqlite"
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        save_user_index({"schema_version": 1, "projects": [
            {"uid": "p", "database": str(self.db), "name": "Example"},
            {"uid": "secret", "database": str(self.db), "visibility": "private"},
        ]}, self.home)
        with LiteRepository(self.db) as repo:
            for uid in ("p", "secret"):
                repo.upsert_entity(uid=uid, type="project", name=uid)
            for uid, kind, path in (("pool", "pool", "/grand/scan/pool.db"),
                                    ("member", "simulation", "/grand/scan/a"),
                                    ("private-run", "simulation", "/grand/private"),
                                    ("empty", "pool", "/grand/new")):
                repo.upsert_entity(uid=uid, type=kind, name=uid, path=path,
                                   status="prepared", metadata={"machine": "polaris"})
                repo.add_relation(source_uid=uid, relation_type="member_of",
                                  target_uid="secret" if uid == "private-run" else "p")
            repo.add_relation(source_uid="member", relation_type="member_of", target_uid="pool")
        self.parent = dict(job_id="123.site", job_name="scan", state="Q", status="Pending",
                           path="/lus/grand/projects/scan", nodes=8, owner="alice")
        self.child = dict(self.parent, job_id="124.site", state="H", status="Held", dependency="afterok:123.site")

    def data(self, *jobs, minute=0, complete=True, owner="alice"):
        stamp = (self.now + timedelta(minutes=minute)).isoformat()
        return dict(machine="polaris", owner=owner, checked_at=stamp, complete=complete, jobs=list(jobs))

    def refresh(self, *jobs, **kwargs):
        return refresh_jobs(self.home, ["polaris"], lambda site: self.data(*jobs, **kwargs))

    def test_same_allocation_chain_both_views_no_folder_or_worker_side_effects(self):
        before = self.db.read_bytes()
        save_history(self.home, dict(self.data(), scheduler_jobs=self.data(self.parent, self.child)))
        self.assertEqual(list_folders(self.home)["jobs"], [])
        with patch("subprocess.Popen") as process:
            snapshot = local_snapshot(self.now, self.home)
            process.assert_not_called()
        self.assertEqual([j["status"] for j in snapshot["scheduler_jobs"]], ["Pending", "Held"])
        self.assertEqual([j["links"][0]["target_uid"] for j in snapshot["scheduler_jobs"]], ["pool", "pool"])
        self.assertEqual(snapshot["scheduler_jobs"][1]["dependency"], "afterok:123.site")
        project = next(p for p in snapshot["projects"] if p["uid"] == "p")
        self.assertEqual(project["pool_groups"][0]["member_uids"], ["member"])
        self.assertEqual(project["simulations"][0]["status"], "prepared")
        self.assertNotIn("/grand", json.dumps(snapshot["scheduler_jobs"]))
        self.assertEqual(before, self.db.read_bytes())

    def test_unknown_conflicting_private_and_direct_links(self):
        jobs = [dict(self.parent, job_id=f"{number}.site", path=path)
                for number, path in enumerate(("/grand/unknown", "/grand/private", "/grand/new", "/grand/scan/a"), 1)]
        jobs.append(dict(self.parent, target_uid="member", target_kind="simulation", project_uid="p"))
        self.refresh(*jobs)
        view = local_snapshot(self.now, self.home)
        self.assertEqual([len(j["links"]) for j in view["scheduler_jobs"]], [0, 0, 1, 1, 0])
        self.assertEqual([j["links"][0]["target_uid"] for j in view["scheduler_jobs"] if j["links"]],
                         ["empty", "member"])

    def test_partial_checks_owner_switch_and_stale_cache(self):
        self.refresh(self.parent, self.child, minute=-4)
        self.refresh(dict(self.parent, state="R", status="Running"), complete=False, minute=-3)
        first, second = local_snapshot(self.now, self.home)["scheduler_jobs"]
        self.assertFalse(first["stale"])
        self.assertTrue(second["stale"])
        self.assertEqual(second["status"], "Held")
        def offline(site):
            raise ValueError("Connect to the site")
        refresh_jobs(self.home, ["polaris"], offline)
        self.assertTrue(all(j["stale"] for j in local_snapshot(self.now, self.home)["scheduler_jobs"]))
        self.refresh(dict(self.parent, owner="bob"), owner="bob")
        self.refresh(self.parent, minute=-1)
        job, = local_snapshot(self.now + timedelta(days=2), self.home)["scheduler_jobs"]
        self.assertEqual(job["owner"], "bob")
        self.assertTrue(job["stale"])

    def test_refresh_only_contacts_explicit_supported_sites_once(self):
        with patch("dlite.menubar.scheduler_jobs.discover_jobs", return_value=self.data(self.parent)) as fetch:
            with self.assertRaises(ValueError):
                refresh_jobs(self.home, ["other"], fetch)
            fetch.assert_not_called()
            refresh_jobs(self.home, ["polaris", "polaris"], fetch)
            fetch.assert_called_once_with("polaris")
