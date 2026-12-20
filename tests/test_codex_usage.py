"""Only the app samples opt-in local metadata. No session or message tables are needed."""
import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from dlite.adapters.codex_usage import _ledger_path, codex_usage
from dlite.core.agent_usage import record_read, set_usage_enabled
from dlite.menubar import snapshot, status_sync


class LocalCounterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name)
        self.config = home / "settings"
        self.source = home / "state_5.sqlite"
        env = patch.dict(os.environ, HOME=str(home), CODEX_HOME=str(home), DATAMAK_HOME=str(self.config))
        env.start()
        self.addCleanup(env.stop)
        self.time = datetime(2026, 1, 15, 15, 0, tzinfo=timezone.utc)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, created_at INTEGER, tokens_used INTEGER)")
        self.update("never-store-this-id", 10000)

    def update(self, key, value, born=0):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT OR REPLACE INTO threads VALUES (?,?,?)", (key, born, value))

    def test_off_reads_no_source_and_changes_no_files(self):
        with patch("dlite.adapters.codex_usage._read_counters", side_effect=AssertionError("source accessed")):
            self.assertFalse(codex_usage(self.config)["enabled"])
        self.assertFalse(_ledger_path(self.config).exists())

    def test_deltas_resets_new_threads_days_and_source_privacy(self):
        before = self.source.read_bytes()
        self.assertEqual(codex_usage(self.config, enable=True, now=self.time)["periods"]["0"], 0)
        self.assertEqual(self.source.read_bytes(), before)
        self.update("never-store-this-id", 10100)
        self.update("new", 23, int(self.time.timestamp()) + 1)
        self.update("preexisting", 8888, 1)
        for i in range(2):
            totals = codex_usage(self.config, now=self.time + timedelta(minutes=i+1))
            self.assertEqual(totals["periods"]["1"], 100)
        self.update("new", 3)
        self.update("never-store-this-id", 10110)
        report = codex_usage(self.config, now=self.time + timedelta(days=7))
        self.assertEqual(report["periods"], {"1": 10, "7": 10, "30": 110, "0": 110})
        self.assertNotIn(b"never-store-this-id", _ledger_path(self.config).read_bytes())
        self.assertFalse(codex_usage(self.config / "other")["enabled"])

    def test_first_positive_value_can_inherit_history_even_after_a_zero(self):
        codex_usage(self.config, enable=True, now=self.time)
        self.update("initially-empty", 0, int(self.time.timestamp()) + 1)
        self.update("inherited", 120000000, int(self.time.timestamp()) + 1)
        first = codex_usage(self.config, now=self.time + timedelta(minutes=1))
        self.assertEqual(first["periods"]["1"], 0)
        self.update("initially-empty", 120000000)
        self.update("inherited", 120000007)
        second = codex_usage(self.config, now=self.time + timedelta(minutes=2))
        self.assertEqual(second["comparison"]["1"], 7)
        self.update("initially-empty", 120000003)
        third = codex_usage(self.config, now=self.time + timedelta(minutes=3))
        self.assertEqual(third["comparison"]["1"], 10)

    def test_pause_excludes_gap_and_preserves_existing_history(self):
        codex_usage(self.config, enable=True, now=self.time)
        self.update("never-store-this-id", 10100)
        codex_usage(self.config, now=self.time + timedelta(minutes=1))
        codex_usage(self.config, enable=False)
        self.update("never-store-this-id", 55555)
        with patch("dlite.adapters.codex_usage._read_counters", side_effect=AssertionError):
            self.assertEqual(codex_usage(self.config)["periods"]["0"], 100)
        codex_usage(self.config, enable=True, now=self.time + timedelta(minutes=3))
        self.update("never-store-this-id", 55559)
        report = codex_usage(self.config, now=self.time + timedelta(minutes=4))
        self.assertEqual(report["periods"]["0"], 104)
        self.assertEqual(report["comparison"]["0"], 4)

    def test_app_refresh_comparison_and_unavailable_source(self):
        args = SimpleNamespace(action="set-codex-usage", source="database", config_dir=self.config)
        with patch("sys.stdin", io.StringIO('{"enabled": 1}')):
            self.assertEqual(status_sync.run(args)["state"], "unavailable")
        with patch("sys.stdin", io.StringIO('{"enabled": true}')):
            self.assertEqual(status_sync.run(args)["state"], "applied")
        set_usage_enabled(self.config, True)
        record_read(self.config, "find-projects", 350, 100)
        self.update("never-store-this-id", 12000)
        with patch("sys.argv", ["snapshot.py", "--collect-usage"]), redirect_stdout(io.StringIO()):
            snapshot.main()
        args.action = "agent-usage"
        report = status_sync.run(args)
        self.assertEqual(report["codex"]["comparison"]["1"], 2000)
        self.assertEqual(report["since_bytes"]["1"], 350)
        with patch("dlite.adapters.codex_usage._read_counters", side_effect=sqlite3.OperationalError):
            report = status_sync.run(args)
            self.assertTrue(report["codex"]["message"])
            self.assertEqual(report["codex"]["periods"]["0"], 2000)
            self.assertEqual(report["total"]["calls"], 1)
