"""Exercise opted-in CLI counters and the local app's private receipt inbox."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from dlite.cli import build_parser
from dlite.core import agent_usage as usage


class UsageRecordingTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.config = self.home / "personal"
        self.inbox_root = self.home / "tmp"
        self.inbox_root.mkdir()
        for change in (patch.dict(os.environ, HOME=home.name, DATAMAK_HOME=str(self.config)),
                       patch.object(usage, "_TEMP_ROOT", self.inbox_root)):
            change.start()
            self.addCleanup(change.stop)
        self.parser = build_parser()
        self.db = self.home / "private.sqlite"
        self.cli("init", self.db)
        self.assertFalse(self.config.exists())
        self.assertFalse(list(self.inbox_root.iterdir()))
        self.cli("agent-usage", "--enable")
        self.log = self.config / "agent-usage" / "events.jsonl"

    def cli(self, *argv):
        output = io.StringIO()
        args = self.parser.parse_args(list(map(str, argv)))
        with redirect_stdout(output):
            args.func(args)
        return output.getvalue()

    def sandbox(self):
        original = os.open

        def restricted(path, flags, *args, **kwargs):
            if Path(path) == self.log and flags & os.O_APPEND:
                raise PermissionError("History is read-only in the workspace.")
            return original(path, flags, *args, **kwargs)
        return patch.object(os, "open", restricted)

    def test_full_output_and_imports_count_once_without_content(self):
        packet = self.home / "private.json"
        packet.write_text(json.dumps({"schema_version": 2, "entities": [
            {"uid": "unique-secret", "type": "simulation", "name": "π" * 9000},
        ]}))
        written = self.cli("import-packet", self.db, packet)
        full = self.cli("report", self.db, "--entity", "unique-secret")
        self.assertGreater(len(full.encode()), 16 * 1024)
        compact = self.cli("find-projects")
        self.cli("sync-packet", self.db, packet, "--dry-run")
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            self.cli("import-packet", self.db, self.home / "missing.json")
        report = usage.usage_report(None, include_daily=True)
        self.assertEqual(set(report["operations"]), {"report", "find-projects", "import-packet"})
        self.assertEqual(report["operations"]["report"]["bytes"], len(full.encode()))
        self.assertEqual(report["operations"]["import-packet"]["writes"], 1)
        self.assertEqual(report["total"]["bytes"], len((written + full + compact).encode()))
        self.assertEqual(report["total"]["calls"], 2)
        self.assertEqual(report["total"]["writes"], 1)
        self.assertEqual(report["periods"]["1"], report["total"])
        for private in ("unique-secret", "private.json", "π", str(self.home)):
            self.assertNotIn(private, self.log.read_text())

    def test_aliases_use_canonical_operation_and_config(self):
        other = self.home / "other"
        usage.set_usage_enabled(other, True)
        self.cli("list-campaigns", "--json", "--config-dir", other)
        self.assertEqual(usage.usage_report(other)["operations"]["list-projects"]["calls"], 1)
        self.assertEqual(usage.usage_report(None)["total"]["calls"], 0)

    def test_since_bytes_intersects_baseline_and_calendar_windows(self):
        # Use local noon on each day to stay away from timezone transitions.
        now = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        stamps = [(now - timedelta(days=n)).astimezone(timezone.utc) for n in (45, 30, 29, 7, 6, 1, 0)]
        with self.log.open("a") as stream:
            for stamp in stamps:
                print(json.dumps({"utc": stamp.isoformat(), "operation": "report",
                                  "bytes": 120, "elapsed_us": 2}), file=stream)
        report = usage.usage_report(None, include_daily=True, since=stamps[1].isoformat())
        self.assertEqual(report["since_bytes"], {"0": 720, "30": 600, "7": 360, "1": 120})
        self.assertEqual(report["total"]["bytes"], 840)
        self.assertNotIn("since_bytes", usage.usage_report(None))
        self.assertEqual(usage.usage_report(None, since=stamps[-1].isoformat())["since_bytes"]["30"], 120)

    @unittest.skipUnless(os.name == "posix", "Private sandbox inbox uses POSIX file permissions")
    def test_sandboxed_cli_to_local_app_once_and_scoped(self):
        before = self.log.read_bytes()
        with self.sandbox():
            output = self.cli("find-projects", "sensitive query")
            self.assertEqual(usage.usage_report(None)["total"]["calls"], 0)
        self.assertEqual(self.log.read_bytes(), before)
        receipt, = self.inbox_root.glob("*/*.json")
        self.assertFalse(receipt.parent.stat().st_mode & 0o077)
        self.assertFalse(receipt.stat().st_mode & 0o077)
        self.assertNotIn("sensitive", receipt.read_text())
        self.assertEqual(set(json.loads(receipt.read_text())), {"operation", "bytes", "elapsed_us", "utc"})
        self.assertEqual(usage.usage_report(self.home / "other", enable=True)["total"]["calls"], 0)
        # Simulate a collector interruption after the append and before receipt removal.
        with patch.object(Path, "unlink", side_effect=OSError("busy")):
            self.assertEqual(usage.collect_pending(), 1)
        self.assertTrue(receipt.exists())
        report = usage.usage_report(None, include_daily=True)
        self.assertFalse(receipt.exists())
        self.assertEqual(report["total"]["calls"], 1)
        self.assertEqual(report["total"]["bytes"], len(output.encode()))
        self.assertEqual(report["total"], report["periods"]["1"])
        self.assertEqual(usage.collect_pending(), 0)

    @unittest.skipUnless(os.name == "posix", "Private sandbox inbox uses POSIX file permissions")
    def test_pending_validation_budget_and_disable(self):
        with self.sandbox():
            self.cli("list-projects", "--json")
            self.cli("find-projects")
        with patch.object(usage, "_BATCH_SIZE", 1):
            self.assertEqual(usage.collect_pending(), 1)
        receipt, = self.inbox_root.glob("*/*.json")
        bad = receipt.with_name("a" * 32 + ".json")
        bad.write_text(json.dumps({**json.loads(receipt.read_text()), "path": "private"}))
        bad.chmod(0o600)
        link = receipt.with_name("b" * 32 + ".json")
        link.symlink_to(self.log)
        self.cli("agent-usage", "--disable")
        self.assertTrue(link.is_symlink())
        self.assertTrue(bad.exists())
        self.assertFalse(receipt.exists())
        self.assertNotIn("private", self.log.read_text())
        self.cli("find-projects")
        self.assertEqual(usage.usage_report(None)["total"]["calls"], 2)
