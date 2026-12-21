"""Check home and checkout selection without using the user's registry."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dlite import cli
from dlite.core import agent_usage, literature, user_config
from dlite.tools import datamak_hpc_acceptance as acceptance


class DLitePaths(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = patch.dict(os.environ, {"HOME": tmp.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.old = self.home / ".datamak"
        self.new = self.home / ".dlite"

    def check_home(self, expected):
        self.assertEqual(user_config.default_config_dir(), expected)
        self.assertEqual(acceptance.default_datamak_home(), expected)
        self.assertEqual(literature.default_literature_path(), expected / "literature.sqlite")
        self.assertEqual(agent_usage._directory(None), expected / "agent-usage")

    def list_ids(self, *options):
        args = cli.build_parser().parse_args(["list-projects", "--json", *options])
        output = StringIO()
        with redirect_stdout(output):
            args.func(args)
        return [item["uid"] for item in json.loads(output.getvalue())]

    def test_fresh_home_reads_create_nothing(self):
        self.check_home(self.new)
        self.assertEqual(self.list_ids(), [])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_existing_registry_survives_empty_new_home(self):
        self.old.mkdir()
        (self.old / "projects.json").write_text('{"schema_version":1,"projects":[{"uid":"old"}]}')
        self.check_home(self.old)
        self.new.mkdir()
        self.check_home(self.old)
        self.assertEqual(self.list_ids(), ["old"])
        self.assertEqual(list(self.new.iterdir()), [])
        (self.new / "projects.json").write_text('{"schema_version":1,"projects":[{"uid":"new"}]}')
        self.check_home(self.new)
        self.assertEqual(self.list_ids(), ["new"])
        self.assertEqual(self.list_ids("--config-dir", str(self.old)), ["old"])

    def test_legacy_campaigns_and_existing_stores(self):
        self.old.mkdir()
        (self.old / "literature.sqlite").touch()
        self.check_home(self.old)
        (self.old / "campaigns.json").write_text('{"schema_version":1,"campaigns":[{"uid":"campaign"}]}')
        self.new.mkdir()
        self.assertEqual(self.list_ids(), ["campaign"])

    def test_explicit_directory_then_new_and_legacy_environment(self):
        os.environ.update(DATAMAK_HOME="~/old", DLITE_HOME="")
        self.check_home(self.home / "old")
        os.environ["DLITE_HOME"] = "~/chosen"
        self.check_home(self.home / "chosen")
        self.old.mkdir()
        (self.old / "projects.json").write_text('{"schema_version":1,"projects":[{"uid":"explicit"}]}')
        self.assertEqual(self.list_ids(), [])
        self.assertEqual(self.list_ids("--config-dir", str(self.old)), ["explicit"])

    def test_checkout_paths(self):
        checkout = Path(__file__).resolve().parents[1]
        for settings, expected in (
            ({}, checkout),
            ({"DATAMAK_LITE_ROOT": "~/old"}, self.home / "old"),
            ({"DLITE_ROOT": "~/chosen"}, self.home / "chosen"),
        ):
            os.environ.update(settings)
            self.assertEqual(acceptance.project_root(), expected.resolve())

    def test_standalone_cli_accepts_both_spellings(self):
        parser = acceptance.build_parser()
        for name in ("dlite", "datamak"):
            home = ["--machine", "test", f"--{name}-home", "/home/test"]
            run = parser.parse_args(["run", *home, f"--{name}-root", "/test"])
            self.assertEqual(run.datamak_home, "/home/test")
            self.assertEqual(run.datamak_root, "/test")
            self.assertEqual(parser.parse_args(["show", *home]).datamak_home, "/home/test")
