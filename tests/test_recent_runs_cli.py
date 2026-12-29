"""Compact CLI pagination, filters and metering on a disposable registry."""
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dlite.cli import build_parser
from dlite.core.repository import LiteRepository
from dlite.core.user_config import load_user_index, save_user_index
from tests.benchmarks.catalog import STALE, seed_catalog


class RecentRunsCliTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).resolve()
        for setting in (patch.dict(os.environ, DLITE_HOME=str(self.root / "empty")),
                        patch("dlite.core.agent_usage._TEMP_ROOT", self.root)):
            setting.start()
            self.addCleanup(setting.stop)
        seed_catalog(self.root, 12)
        self.parser = build_parser()

    def cli(self, command, *options, error=False):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            argv = [command, "--config-dir", str(self.root), *map(str, options)]
            if error:
                with self.assertRaises(SystemExit):
                    args = self.parser.parse_args(argv)
                    args.func(args)
                self.assertEqual(output.getvalue(), "")
                return errors.getvalue()
            args = self.parser.parse_args(argv)
            args.func(args)
        self.assertEqual(errors.getvalue(), "")
        return json.loads(output.getvalue())

    def test_project_pages_filter_before_counting_and_slicing(self):
        index = load_user_index(self.root)
        index["projects"].extend({"uid": f"scan{i}", "visibility": "private" if i == 2 else "public"}
                                 for i in range(7))
        save_user_index(index, self.root)
        first = self.cli("find-projects", "scan")
        self.assertEqual((first["total"], first["next_cursor"]), (6, 5))
        last = self.cli("find-projects", "scan", "--cursor", first["next_cursor"])
        self.assertTrue(last["ambiguous"])
        self.assertIsNone(last["next_cursor"])
        self.assertEqual([p["uid"] for p in first["matches"] + last["matches"]],
                         ["scan0", "scan1", "scan3", "scan4", "scan5", "scan6"])
        self.assertIn("cursor", self.cli("find-projects", "--cursor", -1, error=True))

    def test_catalog_pages_filters_and_usage(self):
        self.cli("agent-usage", "--enable")
        page = self.cli("recent-runs")
        self.assertEqual((page["source"], page["live_checked"]), ("catalog", False))
        self.assertEqual((page["total"], len(page["runs"]), page["next_cursor"]), (13, 10, 10))
        last = self.cli("recent-runs", "--cursor", page["next_cursor"], "--limit", 3)
        self.assertEqual((len(last["runs"]), last["next_cursor"]), (3, None))
        first, = self.cli("recent-runs", "--order-by", "observed_at", "--limit", 1)["runs"]
        self.assertEqual(first["uid"], STALE)
        pool, = self.cli("recent-runs", "--project-uid", "beta", "--code", "gx",
                         "--machine", "perlmutter", "--state", "Failed", "--group-by", "pool")["runs"]
        self.assertEqual((pool["pool_uid"], pool["matched_count"], pool["total"]), ("scan", 1, 12))
        report = self.cli("agent-usage")
        self.assertEqual(report["operations"]["recent-runs"]["calls"], 4)
        self.assertEqual(report["total"]["writes"], 0)

    def test_invalid_arguments_and_oversized_results(self):
        for args in [(self.root / "shared.sqlite",), ("--limit", 0), ("--limit", 51),
                     ("--cursor", -1), ("--order-by", "name"), ("--group-by", "project")]:
            with self.subTest(args=args):
                self.assertTrue(self.cli("recent-runs", *args, error=True))
        with LiteRepository(self.root / "shared.sqlite") as repo:
            uid = "x" * 17000
            repo.upsert_entity(uid=uid, name="Long UID", type="simulation", status="oversized")
            repo.add_relation(source_uid=uid, relation_type="member_of", target_uid="beta")
        self.assertIn("16 KiB", self.cli("recent-runs", "--state", "oversized", error=True))
