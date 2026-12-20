"""Small checks for the measurement harness. No timing thresholds."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.benchmarks.__main__ import run, summary
from tests.benchmarks.workloads import measure, scope_rejection


class BenchmarkTests(unittest.TestCase):
    def test_disposable_catalog_and_evidence(self):
        with tempfile.TemporaryDirectory() as parent:
            registry = Path(parent) / "projects.json"
            registry.write_text("this registry must never be loaded")
            with patch.dict(os.environ, DATAMAK_HOME=parent, HOME=parent, CODEX_HOME=parent):
                report, texts = run([5], 1)
                self.assertEqual(os.environ["DATAMAK_HOME"], parent)
            self.assertEqual(registry.read_text(), "this registry must never be loaded")
            self.assertEqual(list(Path(parent).iterdir()), [registry])
        self.assertNotIn(parent, json.dumps([report, texts]))
        self.assertNotIn("dlite-bench-", json.dumps([report, texts]))
        self.assertEqual(texts["resolve_profile"], "/fixture/beta/profile.json\n")
        self.assertIn("simulation: 5\n", texts["profile_status"])
        for name in ("profile_scope", "cli_scope", "project_cases", "pool_membership", "case_counts",
                     "archive_review", "stale_activity", "failure_log", "restart_record", "figure_source"):
            self.assertTrue(report["checks"]["5." + name], name)
        for stage in ("insert", "replay"):
            self.assertTrue(report["checks"][f"import.{stage}_members"])
        self.assertGreater(report["metrics"]["5.snapshot_selects"], 0)
        self.assertEqual(report["metrics"]["5.skill_bytes"], len(texts["skill"].encode("utf-8")))
        for name in ("failed_import_atomic", "pool_preserves_history", "missing_status_read_only",
                     "sync_dry_run_read_only"):
            item = report["integrity"][name]
            self.assertEqual(report["checks"][name], item["observed"] == item["expected"])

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
