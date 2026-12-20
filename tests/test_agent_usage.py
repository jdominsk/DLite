"""Compact response metering is opt-in and independent of the project database."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dlite.cli import build_parser
from dlite.core.agent_usage import record_read
from dlite.core.user_config import load_user_index, save_user_index
from tests.benchmarks.catalog import FAILED, seed_catalog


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

    def test_only_successful_compact_reads_and_no_content(self):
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
        self.cli("project-status", "--project-uid", "beta")
        record_read(None, "unknown operation", 10, 10)
        report = self.report()
        self.assertEqual(report["total"]["calls"], 4)
        size = sum(len(s.encode("utf-8")) for s in results)
        self.assertEqual(report["total"]["bytes"], size)
        self.assertEqual(report["total"]["estimated_response_tokens"], round(size / 3.5))
        events = [json.loads(s) for s in self.events.read_bytes().splitlines()[1:]]
        self.assertEqual([e["operation"] for e in events],
                         ["find-projects", "project-summary", "find-runs", "entity-evidence.failure"])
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
