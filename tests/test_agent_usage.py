"""Compact response metering is opt-in and independent of the project database."""
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

from dlite.cli import build_parser
from dlite.core.agent_usage import record_read
from dlite.core.user_config import load_user_index, save_user_index
from dlite.menubar import status_sync
from dlite.menubar.snapshot import local_snapshot
from tests.benchmarks.catalog import FAILED, NOW, seed_catalog


class AgentUsageTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name)
        env = patch.dict(os.environ, HOME=home.name, DATAMAK_HOME=home.name, CODEX_HOME=home.name)
        env.start()
        self.addCleanup(env.stop)
        seed_catalog(self.root, 5)
        self.directory = self.root / "agent-usage"
        self.events = self.directory / "events.jsonl"
        self.parser = build_parser()

    def cli(self, *argv, error=False, warning=False):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            args = self.parser.parse_args(list(map(str, argv)))
            if error:
                with self.assertRaises(SystemExit) as failure:
                    args.func(args)
                self.assertEqual(failure.exception.code, 1)
                self.assertEqual(output.getvalue(), "")
                return
            args.func(args)
        if warning:
            self.assertIn("could not record usage", errors.getvalue())
        else:
            self.assertEqual(errors.getvalue(), "")
        return output.getvalue()

    def report(self, *argv):
        return json.loads(self.cli("agent-usage", *argv))

    def app(self, action, payload=None):
        output = io.StringIO()
        argv = ["status_sync.py", "--config-dir", str(self.root), action]
        with patch("sys.argv", argv), patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(output):
            status_sync.main()
        return json.loads(output.getvalue())

    def test_app_and_cli_share_counts_without_touching_registry(self):
        registry = self.root / "projects.json"
        before = registry.read_bytes()
        with patch.dict(os.environ, DATAMAK_HOME=str(self.root / "other")):
            self.assertFalse(local_snapshot(NOW, self.root)["agent_usage_enabled"])
            self.assertFalse(self.app("agent-usage")["enabled"])
            self.assertFalse(self.directory.exists())
            self.assertEqual(self.app("set-agent-usage", {"enabled": True})["state"], "applied")
            with patch("dlite.core.agent_usage._events", side_effect=AssertionError("opened log")):
                self.assertTrue(local_snapshot(NOW, self.root)["agent_usage_enabled"])
            self.cli("find-projects")
            self.cli("find-projects", "--config-dir", self.root)
            report = self.app("agent-usage")
            self.assertEqual(report["total"]["calls"], 1)
            cli = self.report("--config-dir", self.root)
            self.assertEqual({key: report[key] for key in cli}, cli)
            self.assertEqual(report["periods"]["1"], cli["total"])
            self.assertEqual(self.app("set-agent-usage", {"enabled": False})["state"], "applied")
            self.assertFalse(local_snapshot(NOW, self.root)["agent_usage_enabled"])
            self.cli("find-projects", "--config-dir", self.root)
            self.assertEqual(self.app("agent-usage")["total"], report["total"])
        self.assertEqual(registry.read_bytes(), before)


    def test_app_rejects_bad_setting_and_can_stop_with_unreadable_history(self):
        for payload in (None, {}, {"enabled": "false"}, {"enabled": 1}, {"enabled": True, "extra": True}):
            self.assertEqual(self.app("set-agent-usage", payload)["state"], "unavailable")
        self.assertFalse(self.directory.exists())
        self.report("--enable")
        self.events.write_text("unrelated")
        self.assertEqual(self.app("agent-usage")["state"], "unavailable")
        self.assertEqual(self.app("set-agent-usage", {"enabled": False})["state"], "applied")
        self.assertFalse(local_snapshot(NOW, self.root)["agent_usage_enabled"])
        (self.directory / "enabled").write_text("invalid")
        snapshot = local_snapshot(NOW, self.root)
        self.assertIsNone(snapshot["agent_usage_enabled"])
        self.assertEqual(len(snapshot["projects"]), 2)

    def test_usage_windows_cover_local_days_and_sum_bytes_before_rounding(self):
        # March 8, 2026 in New York starts at 05:00 UTC and ends at 04:00 UTC.
        stamps = [
            "2026-02-07T04:59:59Z", "2026-02-07T05:00:00Z",  # outside / inside 30 days
            "2026-03-02T04:59:59Z", "2026-03-02T05:00:00Z",  # outside / inside 7 days
            "2026-03-08T04:59:59Z", "2026-03-08T05:00:00Z",  # yesterday / today
            "2026-03-09T03:59:59+00:00",                       # still today
        ]
        self.report("--enable")
        with self.events.open("a") as stream:
            for stamp in stamps:
                event = {"utc": stamp, "operation": "find-projects", "bytes": 12, "elapsed_us": 30}
                print(json.dumps(event), file=stream)
        self.report("--disable")
        try:
            with patch.dict(os.environ, TZ="America/New_York"), patch("dlite.core.agent_usage.date") as local:
                time.tzset()
                local.today.return_value = date(2026, 3, 8)
                report = self.app("agent-usage")
        finally:
            time.tzset()
        self.assertFalse(report["enabled"])
        self.assertEqual(report["total"]["calls"], 7)
        self.assertEqual(report["skipped"], 0)
        for days, calls in (("1", 2), ("7", 4), ("30", 6)):
            self.assertEqual(report["periods"][days], {
                "calls": calls, "writes": 0, "bytes": 12 * calls, "elapsed_us": 30 * calls,
                "estimated_response_tokens": round(12 * calls / 3.5),
            })
        daily = report["daily"]
        self.assertEqual(len(daily), 30)
        self.assertEqual((daily[0]["date"], daily[-1]["date"]), ("2026-02-07", "2026-03-08"))
        self.assertEqual([day["calls"] for day in daily[-7:]], [1, 0, 0, 0, 0, 1, 2])
        self.assertEqual(daily[-1]["estimated_response_tokens"], report["periods"]["1"]["estimated_response_tokens"])
        self.assertNotIn("daily", self.report())

    def test_empty_days_and_unusable_timestamps(self):
        empty = self.app("agent-usage")
        self.assertEqual(len(empty["daily"]), 30)
        self.assertTrue(all(day["calls"] == 0 for day in empty["daily"]))
        self.assertFalse(self.directory.exists())
        self.report("--enable")
        with self.events.open("a") as stream:
            for stamp in (None, "wrong", "2026-01-04T00:00:00"):
                print(json.dumps({"utc": stamp, "operation": "find-runs", "bytes": 80, "elapsed_us": 1}),
                      file=stream)
        report = self.app("agent-usage")
        self.assertEqual(report["skipped"], 3)
        self.assertEqual(self.report()["skipped"], 3)
        self.assertEqual(report["periods"], empty["periods"])

    def test_default_off_and_scoped_to_config(self):
        self.cli("find-projects")
        self.assertFalse(self.report()["enabled"])
        self.assertFalse(self.directory.exists())
        other = self.root / "other"
        self.assertTrue(self.report("--config-dir", other, "--enable")["enabled"])
        self.cli("find-projects", "--config-dir", other)
        self.cli("find-projects")
        self.assertEqual(self.report("--config-dir", other)["total"]["calls"], 1)
        self.assertEqual(self.report()["total"]["calls"], 0)
        self.assertFalse(self.directory.exists())

    def test_only_successful_reads_and_no_content(self):
        index = load_user_index()
        index["projects"][1]["name"] = "Bêta"
        save_user_index(index)
        before = (self.root / "shared.sqlite").read_bytes()
        original = self.cli("find-projects", "beta")
        self.assertIn("Bêta", original)
        self.report("--enable")
        results = [
            self.cli("find-projects", "beta"),
            self.cli("project-summary", "--project-uid", "beta"),
            self.cli("find-runs", "--project-uid", "beta", "--state", "failed"),
            self.cli("entity-evidence", "--project-uid", "beta", "--entity", FAILED, "--topic", "failure"),
        ]
        self.assertEqual(original, results[0])
        self.cli("project-summary", "--project-uid", "missing", error=True)
        results.append(self.cli("project-status", "--project-uid", "beta"))
        record_read(None, "unknown operation", 10, 10)
        report = self.report()
        self.assertEqual(report["total"]["calls"], 5)
        size = sum(len(s.encode("utf-8")) for s in results)
        self.assertEqual(report["total"]["bytes"], size)
        self.assertEqual(report["total"]["estimated_response_tokens"], round(size / 3.5))
        events = [json.loads(s) for s in self.events.read_bytes().splitlines()[1:]]
        self.assertEqual([e["operation"] for e in events],
                         ["find-projects", "project-summary", "find-runs", "entity-evidence.failure", "project-status"])
        for event, response in zip(events, results):
            self.assertEqual(set(event), {"utc", "operation", "bytes", "elapsed_us"})
            self.assertGreaterEqual(event["elapsed_us"], 0)
            self.assertEqual(event["bytes"], len(response.encode("utf-8")))
            self.assertEqual(report["operations"][event["operation"]]["bytes"], event["bytes"])
        self.assertEqual(report["total"]["elapsed_us"], sum(e["elapsed_us"] for e in events))
        self.assertEqual((self.root / "shared.sqlite").read_bytes(), before)

    def test_disable_preserves_history_and_invalid_events_are_skipped(self):
        self.report("--enable")
        self.cli("find-projects")
        self.assertFalse(self.report("--disable")["enabled"])
        data = self.events.read_bytes()
        self.cli("find-projects")
        self.assertEqual(self.events.read_bytes(), data)
        with self.events.open("ab") as log:
            log.write(b'bad\n{"operation":"unknown","bytes":4,"elapsed_us":5}\n')
        report = self.report("--enable")
        self.assertEqual(report["skipped"], 2)
        self.assertEqual(report["total"]["calls"], 1)
        self.cli("find-projects")
        self.assertEqual(self.report()["total"]["calls"], 2)

    def test_invalid_marker_or_log_does_not_change_a_read(self):
        original = self.cli("find-projects")
        self.report("--enable")
        marker = self.directory / "enabled"
        marker.write_text("unrelated")
        data = self.events.read_bytes()
        self.assertEqual(self.cli("find-projects", warning=True), original)
        self.assertEqual(self.events.read_bytes(), data)
        self.cli("agent-usage", "--disable", error=True)
        self.assertEqual(marker.read_text(), "unrelated")
        marker.write_text("")
        self.events.write_bytes(b"other file\n")
        self.assertEqual(self.cli("find-projects", warning=True), original)
        self.cli("agent-usage", "--enable", error=True)
        self.assertEqual(self.events.read_bytes(), b"other file\n")

    def test_unavailable_recorder_does_not_change_a_read(self):
        original = self.cli("find-projects")
        with patch("dlite.core.agent_usage.record_read", side_effect=OSError("unavailable")):
            self.assertEqual(self.cli("find-projects", warning=True), original)
