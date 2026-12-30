"""Shared simulation labels, pool membership and dates, independent of any UI."""
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from dlite.core.repository import LiteRepository, ReadOnlyRepository
from dlite.core.simulation_summary import catalog_runs, pool_summary, run_display
from dlite.core.simulation_times import simulation_times
from tests.benchmarks.catalog import NOW


class SimulationSummaryTests(unittest.TestCase):
    def summary(self, *statuses):
        members = []
        for status in statuses:
            status, metadata = status if isinstance(status, tuple) else (status, {})
            row = {"status": status, "path": None}
            members.append(dict(status=status, machine=None, code=None, **run_display(row, metadata, NOW)))
        return pool_summary({"uid": "pool", "status": "queued"}, members)

    def test_compare_the_whole_badge(self):
        self.assertIsNone(self.summary()["derived_status"])
        self.assertEqual(self.summary("SUCCESS", "complete")["derived_status"], "completed")
        mixed = self.summary(*(["INTERRUPTED"] * 69 + ["CRASHED"]))
        self.assertEqual((mixed["recorded_status"], mixed["derived_status"]), ("queued", "mixed"))
        self.assertEqual(mixed["counts"], {"INTERRUPTED": 69, "CRASHED": 1})
        stopped = self.summary("walltime_stopped_medium_debug_variant", "stopped_walltime_limit")
        self.assertEqual((stopped["derived_status"], stopped["title"]), ("attention", "Stopped · wall time"))
        self.assertEqual(self.summary("q", "submitted")["derived_status"], "pending")
        self.assertEqual(self.summary("unclassified", "other")["derived_status"], "mixed")

    def test_stale_and_dismissed_members_do_not_override_current_activity(self):
        stale = ("RUNNING", {"machine": "polaris", "checked_at": "2025-12-31T00:00:00Z"})
        dismissed = ("CRASHED", {"status_disposition": "accepted_failure"})
        self.assertEqual(self.summary(stale)["title"], "Stale status")
        self.assertEqual(self.summary(dismissed)["derived_status"], "dismissed")
        self.assertEqual(self.summary(stale, dismissed)["derived_status"], "mixed")
        active = self.summary(stale, dismissed, ("RUNNING", {"checked_at": NOW.isoformat()}))
        self.assertEqual((active["derived_status"], active["stale_count"], active["dismissed_count"]),
                         ("running", 1, 1))

    def test_reference_time_applies_to_nested_attempt_and_recovered_evidence(self):
        row = {"status": "success", "updated_at": "2026-01-01 10:00:00"}
        future = (NOW + timedelta(minutes=6)).isoformat()
        for metadata, kwargs in [
            ({"execution": {"finished_at": future}}, {}),
            ({}, {"attempts": [{"status": "success", "finished_at": future}]}),
            ({}, {"recovered": {"activity_at": future, "activity_source": "Worker end time"}}),
        ]:
            self.assertIsNone(simulation_times(row, metadata, now=NOW, **kwargs)["activity_at"])
            self.assertIsNotNone(simulation_times(row, metadata, now=NOW + timedelta(minutes=2), **kwargs)["activity_at"])

    def test_locations_and_direct_membership(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "catalog.sqlite"
            with LiteRepository(db) as repo:
                for uid, site in (("first", "AURORA.alcf.anl.gov"), ("second", "local")):
                    repo.upsert_entity(uid=uid, type="pool", name=uid,
                                       metadata={"code": "agik", "target_machine": site, "machine": "WEST"})
                for uid, metadata, parents in (
                    ("member", {}, ["first"]), ("ambiguous", {}, ["first", "second"]),
                    ("override", {"target_machine": "flux.pppl.gov", "code": "gx"}, ["first"]),
                    ("hint", {"pool_uid": "second"}, []), ("copy", {}, []),
                ):
                    repo.upsert_entity(uid=uid, type="run", name=uid, path="/work/" + uid, metadata=metadata)
                    for parent in parents:
                        repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=parent)
            with ReadOnlyRepository(db) as repo:
                runs, pools = catalog_runs(repo, repo.list_entities(), now=NOW)
            self.assertEqual(runs["member"]["machine"], "aurora")
            self.assertIsNone(runs["ambiguous"]["machine"])
            self.assertEqual(runs["hint"]["machine"], "laptop")
            self.assertEqual(runs["hint"]["pool_uids"], [])
            self.assertIsNone(runs["copy"]["machine"])
            self.assertEqual(pools["first"]["machines"], ["aurora", "flux"])
            self.assertEqual(pools["first"]["codes"], ["AGIK", "GX"])
            self.assertEqual(pools["second"]["total"], 1)

    def test_catalog_limits_link_and_attempt_queries_to_selected_pools_and_runs(self):
        with TemporaryDirectory() as directory, LiteRepository(Path(directory) / "db") as repo:
            sync = {"remote_status_sync": {"local_status": "success"}}
            for pool in ("scan", "other"):
                repo.upsert_entity(uid=pool, name=pool, type="pool", metadata=sync)
            for uid in ("a", "b", "hidden"):
                repo.upsert_entity(uid=uid, name=uid, type="run", status="success", metadata=sync)
                repo.add_relation(source_uid=uid, relation_type="member_of", target_uid="scan")
            with repo.conn as conn:
                for i in range(6):
                    # The sixth newest attempt is outside the five-attempt history.
                    conn.execute("""INSERT INTO event(entity_id, event_type, status, metadata_json)
                                    SELECT id, 'remote_attempt', 'success', ? FROM entity WHERE type='run'""",
                                 ('{"finished_at":"2026-01-01T01:00:00Z"}' if i == 0 else '{}',))
            rows = [repo.get_entity(uid) for uid in ("scan", "a", "b")]
            queries = []
            repo.conn.set_trace_callback(queries.append)
            runs, pools = catalog_runs(repo, rows, now=NOW)
            repo.conn.set_trace_callback(None)
            self.assertEqual(pools["scan"]["total"], 2)
            self.assertTrue(all(run["activity_at"] is None for run in runs.values()))
            links, = (q for q in queries if "FROM relation" in q)
            attempts, = (q for q in queries if "remote_attempt" in q)
            self.assertIn(f"target_entity_id IN ({rows[0]['id']})", links)
            self.assertIn(f"entity_id IN ({rows[1]['id']},{rows[2]['id']})", attempts)

    def test_local_copy_can_inherit_a_site_but_explicit_laptop_execution_wins(self):
        with TemporaryDirectory() as directory, LiteRepository(Path(directory) / "db") as repo:
            repo.upsert_entity(uid="remote", name="Remote", type="pool", metadata={"target_machine": "aurora"})
            for uid, info in (("copy", {}), ("local", {"target_machine": "laptop", "machine": "WEST"}),
                              ("local_alias", {"machine": "local"}), ("orphan", {})):
                repo.upsert_entity(uid=uid, name=uid, type="simulation", path="/Users/me/run", metadata=info)
                if uid != "orphan":
                    repo.add_relation(source_uid=uid, relation_type="member_of", target_uid="remote")
            runs, _ = catalog_runs(repo, repo.list_entities(), now=NOW)
            self.assertEqual({key: run["machine"] for key, run in runs.items()},
                             {"copy": "aurora", "local": "laptop", "local_alias": "laptop", "orphan": None})
