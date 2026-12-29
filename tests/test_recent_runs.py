"""Cross-project discovery uses public memberships and execution evidence only."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dlite.core.agent_read import MAX_RESPONSE_BYTES
from dlite.core.recent_runs import recent_runs
from dlite.core.repository import LiteRepository, ReadOnlyRepository
from dlite.core.timing_evidence import TimingEvidence, record_timing
from dlite.core.user_config import register_project_profile
from tests.benchmarks.catalog import NOW


class RecentRunsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.db = self.root / "shared.sqlite"
        with LiteRepository(self.db) as repo:
            for uid in ("alpha", "beta", "private"):
                self.register(uid, self.db, visibility="private" if uid == "private" else "public")
                repo.upsert_entity(uid=uid, type="project", name=uid)
            repo.upsert_entity(uid="scan", type="simulation_pool", name="Scan", status="queued")
            for uid in ("alpha", "beta", "private"):
                repo.add_relation(source_uid="scan", relation_type="member_of", target_uid=uid)
            self.add(repo, "a", ["alpha", "beta"], "SUCCESS", "aurora", "AGIK", finished_at="2025-12-20T01:00:00Z")
            self.add(repo, "b", ["beta"], "running", "polaris", "GX", checked_at=NOW.isoformat(),
                     started_at="2026-01-03T01:00:00Z")
            self.add(repo, "hidden", ["private"], "CRASHED", "secret", "ZZ")
            self.add(repo, "orphan", [], "CRASHED", "unassigned", "XX")
            self.add(repo, "standalone", ["alpha"], "SUCCESS", "aurora", "AGIK",
                     pool=False, finished_at="2025-12-27T01:00:00Z")

    def register(self, uid, database, **info):
        profile = self.root / f"{uid}.json"
        profile.write_text(json.dumps(dict(project_uid=uid, database=str(database), **info)))
        register_project_profile(profile, config_dir=self.root)
        return profile

    def add(self, repo, uid, projects, status, site, code, *, pool=True, **info):
        repo.upsert_entity(uid=uid, type="simulation", name=uid, status=status,
                           metadata=dict(machine="WEST", target_machine=site, code=code, **info))
        for target in projects + (["scan"] if pool else []):
            repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=target)

    def query(self, **kwargs):
        return recent_runs(now=NOW, config_dir=self.root, **kwargs)

    def test_one_snapshot_per_database_no_disclosure_or_file_changes(self):
        before = self.db.read_bytes()
        with (patch("dlite.core.recent_runs.ReadOnlyRepository", wraps=ReadOnlyRepository) as op,
              patch("subprocess.Popen") as proc, patch("socket.socket.connect") as connect):
            result = self.query()
            op.assert_called_once_with(self.db)
            proc.assert_not_called()
            connect.assert_not_called()
        self.assertEqual(before, self.db.read_bytes())
        self.assertEqual([r["uid"] for r in result["runs"]], ["b", "standalone", "a"])
        self.assertEqual(result["runs"][-1]["project_uids"], ["alpha", "beta"])
        for text in ("private", "hidden", "orphan", str(self.root)):
            self.assertNotIn(text, json.dumps(result))
        self.assertEqual(self.query(allowed=frozenset())["total"], 0)
        with self.assertRaises(ValueError):
            self.query(project_uid="private")
        with self.assertRaises(ValueError):
            self.query(project_uid="missing")

    def test_rank_by_matches_keep_full_counts_and_unpooled_runs(self):
        pool, standalone = self.query(group_by="pool")["runs"]
        self.assertEqual(standalone["uid"], "standalone")
        self.assertEqual(pool["activity_at"], "2026-01-03T01:00:00Z")
        first, filtered = self.query(group_by="pool", machine="AURORA.alcf.anl.gov", code="agik", state="success")["runs"]
        self.assertEqual(first, standalone)
        self.assertEqual((filtered["total"], filtered["matched_count"]), (2, 1))
        self.assertEqual(filtered["activity_at"], "2025-12-20T01:00:00Z")
        self.assertEqual(filtered["activity_source"], "End of attempt")
        self.assertFalse(filtered["activity_estimated"])
        self.assertIsNone(filtered["observed_at"])
        self.assertEqual(filtered["derived_status"], "running")
        self.assertEqual(filtered["recorded_status"], "queued")
        self.assertEqual(filtered["counts"], {"SUCCESS": 1, "running": 1})
        self.assertEqual(filtered["machines"], ["aurora", "polaris"])
        self.assertEqual(filtered["codes"], ["AGIK", "GX"])
        self.assertEqual(self.query(machine="WEST")["total"], 0)
        alpha = self.query(group_by="pool", project_uid="alpha")["runs"][-1]
        self.assertEqual((alpha["derived_status"], alpha["total"]), ("completed", 1))

    def test_freshness_uses_the_same_observation_as_the_displayed_date(self):
        with LiteRepository(self.db) as repo:
            self.add(repo, "legacy", ["alpha"], "RUNNING", "aurora", "AGIK",
                     remote_status_checked_at=NOW.isoformat())
            self.add(repo, "receipt", ["alpha"], "RUNNING", "aurora", "AGIK")
            with repo.conn as conn:
                conn.execute("BEGIN IMMEDIATE")
                record_timing(conn, repo.get_entity("receipt"),
                              TimingEvidence("worker_check", "history", observed_at=NOW.isoformat()))
        result = self.query(state="running", project_uid="alpha")
        self.assertEqual(len(result["runs"]), 2)
        for row in result["runs"]:
            self.assertEqual(row["observed_at"], "2026-01-04T00:00:00Z")
            self.assertFalse(row["stale"])
        pool, = self.query(project_uid="alpha", group_by="pool", state="running")["runs"]
        self.assertEqual((pool["derived_status"], pool["stale_count"]), ("running", 0))

    def test_visibility_uses_profile_and_project_row_and_does_not_expand_membership(self):
        profile = self.root / "beta.json"
        profile.write_text(json.dumps(dict(project_uid="beta", database=str(self.db), visibility="private")))
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="secret_pool", name="Other", type="pool", metadata={"machine": "secret"})
            repo.add_relation(source_uid="secret_pool", relation_type="member_of", target_uid="beta")
            repo.add_relation(source_uid="standalone", relation_type="member_of", target_uid="secret_pool")
        result = self.query(group_by="pool")
        self.assertNotIn("beta", json.dumps(result))
        self.assertEqual([r.get("uid") or r["pool_uid"] for r in result["runs"]], ["standalone", "scan"])
        self.assertEqual(result["runs"][1]["total"], 1)
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="alpha", type="project", name="Alpha", metadata={"visibility": "private"})
        self.assertEqual(self.query()["runs"], [])

    def test_same_uid_in_other_database_legacy_scope_and_offline_registration(self):
        second = self.root / "other.sqlite"
        self.register("legacy", second)
        self.register("offline", self.root / "absent.sqlite")
        with LiteRepository(second) as repo:
            repo.upsert_entity(uid="legacy", type="project", name="Legacy")
            repo.upsert_entity(uid="a", type="run", name="Undated", status="pending", metadata={"machine": "local"})
        result = self.query()
        self.assertEqual(result["unavailable"], ["offline"])
        self.assertFalse((self.root / "absent.sqlite").exists())
        self.assertEqual(result["total"], 4)
        last = result["runs"][-1]
        self.assertEqual((last["project_uid"], last["uid"], last["machine"]), ("legacy", "a", "laptop"))
        self.assertIsNone(last["activity_at"])
        self.assertIsNone(last["activity_source"])
        self.assertFalse(last["activity_estimated"])

    def test_recovered_estimate_and_current_attempt_use_one_clock(self):
        with LiteRepository(self.db) as repo:
            self.add(repo, "estimate", ["alpha"], "complete", "flux", "GX", pool=False)
            self.add(repo, "retry", ["alpha"], "SUCCESS", "aurora", "AGIK", pool=False, attempt_id=2,
                     remote_status_sync={"local_status": "SUCCESS", "last_job_id": "123"})
            with repo.conn as conn:
                conn.execute("BEGIN IMMEDIATE")
                record_timing(conn, repo.get_entity("estimate"),
                              TimingEvidence("output", "recorded", "2026-01-03T02:00:00Z"))
                for number, date in [(2, "2026-01-03T03:00:00Z"), (1, "2026-01-03T04:00:00Z")]:
                    conn.execute("INSERT INTO event(entity_id, event_type, status, metadata_json) "
                                 "VALUES (?, 'remote_attempt', 'SUCCESS', ?)",
                                 (repo.get_entity("retry")["id"], json.dumps(dict(attempt_id=number, finished_at=date))))
        retry, estimate = self.query(limit=2)["runs"]
        self.assertEqual((retry["uid"], retry["activity_at"]), ("retry", "2026-01-03T03:00:00Z"))
        self.assertEqual(retry["job_id"], "123")
        self.assertIsNone(retry["current_job_id"])
        self.assertEqual((estimate["uid"], estimate["activity_source"]), ("estimate", "Output modification (estimate)"))
        self.assertTrue(estimate["activity_estimated"])

    def test_ties_ignore_catalog_edits_and_polling_and_pages_fit_byte_budget(self):
        with LiteRepository(self.db) as repo:
            for i in range(50):
                self.add(repo, f"run{i:02}", ["beta"], "complete", "frontier", "GX",
                         finished_at="2025-12-31T00:00:00Z", checked_at=f"2026-01-01T00:00:{i:02}Z")
            with repo.conn as conn:
                conn.execute("UPDATE entity SET updated_at='2025-12-30 00:00:00' WHERE uid LIKE 'run%'")
                conn.execute("UPDATE entity SET updated_at='2025-12-31 00:00:00' WHERE uid='run25'")
        expected = [f"run{i:02}" for i in range(50)]
        found = []
        cursor = 0
        while cursor is not None:
            page = self.query(machine="frontier", cursor=cursor, limit=50)
            self.assertLessEqual(len(json.dumps(page, separators=(",", ":")).encode()), MAX_RESPONSE_BYTES)
            found.extend(r["uid"] for r in page["runs"])
            cursor = page["next_cursor"]
        self.assertEqual(found, expected)
        for order, uid in [("updated_at", "run25"), ("observed_at", "run49")]:
            self.assertEqual(self.query(machine="frontier", order_by=order)["runs"][0]["uid"], uid)
