"""Small checks for the measurement harness. No timing thresholds."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.benchmarks.__main__ import run, summary
from tests.benchmarks.catalog import agent_checks
from tests.benchmarks.sqlite_reads import run as compare_sqlite_reads
from tests.benchmarks.workloads import measure, scope_rejection


class BenchmarkTests(unittest.TestCase):
    def test_sqlite_reads_preserve_scope_and_replay(self):
        report = compare_sqlite_reads(size=12, repeat=1)
        self.assertEqual(set(report["variants"]), {"existing", "membership", "events"})
        for label, variant in report["variants"].items():
            with self.subTest(label=label):
                sql = variant["sql"]
                self.assertEqual(sql["timing_full"]["rows"], 14)
                self.assertEqual(sql["timing_grouped"]["rows"], 10)
                self.assertEqual(sql["attempts_grouped"]["rows"], 60)
                self.assertTrue(sql["attempts_grouped"]["plan"])
                self.assertEqual(sql["links_scoped"]["rows"], 1)
                self.assertEqual(variant["components"]["visible_rows"], 15)
                self.assertEqual(variant["writes"]["import.replay_changes"], 0)

    def test_disposable_catalog_and_evidence(self):
        with tempfile.TemporaryDirectory() as parent:
            registry = Path(parent) / "projects.json"
            registry.write_text("this registry must never be loaded")
            with patch.dict(os.environ, DLITE_HOME=parent, HOME=parent, CODEX_HOME=parent):
                report, texts = run([11], 1)
                self.assertEqual(os.environ["DLITE_HOME"], parent)
            self.assertEqual(registry.read_text(), "this registry must never be loaded")
            self.assertEqual(list(Path(parent).iterdir()), [registry])
        self.assertNotIn(parent, json.dumps([report, texts]))
        self.assertNotIn("dlite-bench-", json.dumps([report, texts]))
        self.assertEqual(texts["resolve_profile"], "/fixture/beta/profile.json\n")
        self.assertIn("simulation: 11\n", texts["profile_status"])
        for name in ("profile_scope", "cli_scope", "project_cases", "pool_membership", "case_counts",
                     "archive_review", "stale_activity", "failure_log", "restart_record", "figure_source"):
            self.assertTrue(report["checks"]["11." + name], name)
        for stage in ("insert", "replay"):
            self.assertTrue(report["checks"][f"import.{stage}_members"])
        self.assertGreater(report["metrics"]["11.snapshot_selects"], 0)
        self.assertEqual(report["metrics"]["11.skill_bytes"], len(texts["skill"].encode("utf-8")))
        for name in ("failed_import_atomic", "pool_preserves_history", "missing_status_read_only",
                     "sync_dry_run_read_only"):
            item = report["integrity"][name]
            self.assertEqual(report["checks"][name], item["observed"] == item["expected"])
        for name, ok in report["checks"].items():
            if name.startswith("11.agent_"):
                self.assertTrue(ok, name)
        tasks = report["agent_lookups"]["11"]
        self.assertEqual(tasks["status"]["compact"]["cli_calls"], 1)
        self.assertEqual(tasks["locate_failure"]["full"]["cli_calls"], 2)
        for pair in tasks.values():
            for route in pair.values():
                self.assertEqual(route["bytes"], sum(len(texts[k].encode()) for k in route["contexts"]))
        self.assertIn("11.locate_failure", summary(report))

        # Shorter or overconfident answers must lose the corresponding evidence checks.
        altered = dict(texts)
        for key, changes in (("failure", {"cause": "guessed"}), ("archive", {"items": []}),
                             ("status", {"live_checked": True}), ("directory", {"ambiguous": False})):
            field = "compact_" + key
            altered[field] = json.dumps({**json.loads(texts[field]), **changes})
        results = agent_checks(altered, 11)
        for name in ("agent_failure", "agent_archive", "agent_catalog_only", "agent_ambiguity"):
            self.assertFalse(results[name], name)

    def test_timing_excludes_warmup(self):
        outputs = iter(["warm", "one", "two", "three"])
        ticks = [0, 8_000_000, 10_000_000, 11_000_000, 12_000_000, 15_000_000]
        with patch("tests.benchmarks.workloads.time.perf_counter_ns", side_effect=ticks):
            self.assertEqual(measure(lambda: next(outputs), 3), (3.0, "three"))

    def test_scope_check_rejects_crashes_and_empty_success(self):
        with self.assertRaises(RuntimeError):
            scope_rejection(subprocess.CompletedProcess([], 1, "", "I/O error"))
        self.assertFalse(scope_rejection(subprocess.CompletedProcess([], 0, "", "")))
        self.assertTrue(scope_rejection(subprocess.CompletedProcess([], 1, "", "Outside project scope")))

    def test_compare_reports(self):
        old = dict(fixture_version=1, repeat=3, sizes=[5], environment={}, metrics={"cost": 8},
                   checks={"one": False, "two": True, "three": True})
        new = dict(old, metrics={"cost": 6}, checks={"one": True, "two": False})
        result = summary(new, old)
        for fragment in ("-25.0%", "FIXED  one", "REGRESSED  two", "UNMEASURED  three"):
            self.assertIn(fragment, result)
        subset = summary(new, dict(old, sizes=[5, 100], metrics={"100.cli_ms": 1}))
        self.assertIn("UNMEASURED  100 cases", subset)
        self.assertNotIn("100.cli_ms", subset)
        with self.assertRaises(ValueError):
            summary(new, dict(old, fixture_version=0))
