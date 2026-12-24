from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dlite.menubar import app_update
from dlite.menubar.app_update import UPDATE_CHECKOUT, build_environment


class MenuBarUpdateTest(unittest.TestCase):
    args = SimpleNamespace(lite_root="/chosen/root", python="/chosen/python")
    installed = {UPDATE_CHECKOUT: "/checkout"}

    def test_recorder_only_release_triggers_user_update(self):
        current, newest = "a" * 40, "b" * 40
        with (TemporaryDirectory() as root,
              patch.object(app_update, "command", side_effect=["origin", "", newest, current]) as command,
              patch.object(app_update, "stage_source", return_value="staged") as stage):
            result = app_update.check(SimpleNamespace(revision=current), Path(root) / "DLite.app",
                                      {UPDATE_CHECKOUT: root, app_update.REVISION: current})
        self.assertEqual(result["state"], "staged")
        self.assertEqual(stage.call_args.args[4], newest)
        log = command.call_args_list[2].args
        self.assertIn("dlite/tools/dlite_submit.py", log)
        self.assertIn("dlite/tools/install_recorder.py", log)
        self.assertIn("dlite/menubar", log)

    def test_update_passes_resolved_arguments_to_either_launcher(self):
        env = build_environment(self.args, self.installed, {"DATAMAK_LITE_ROOT": "/old"})
        self.assertEqual(env["DLITE_ROOT"], self.args.lite_root)
        self.assertEqual(env["DATAMAK_LITE_ROOT"], self.args.lite_root)
        self.assertEqual(env["DLITE_PYTHON"], self.args.python)
        self.assertEqual(env["DATAMAK_PYTHON"], self.args.python)
        self.assertEqual(env["DLITE_UPDATE_CHECKOUT"], "/checkout")
        self.assertNotIn("DLITE_HOME", env)
        self.assertNotIn("DATAMAK_HOME", env)

    def test_update_prefers_environment_over_saved_home(self):
        installed = {**self.installed, "DLiteHome": "/saved", "DatamakHome": "/old"}
        for overrides, expected in (
            ({"DLITE_HOME": "/new", "DATAMAK_HOME": "/legacy"}, "/new"),
            ({"DLITE_HOME": "", "DATAMAK_HOME": "/legacy"}, "/legacy"),
            ({}, "/saved"),
        ):
            with self.subTest(overrides=overrides):
                env = build_environment(self.args, installed, overrides)
                self.assertEqual(env["DLITE_HOME"], expected)
                self.assertEqual(env["DATAMAK_HOME"], expected)

    def test_update_reads_legacy_bundle(self):
        installed = {**self.installed, "DatamakHome": "/old"}
        env = build_environment(self.args, installed, {})
        self.assertEqual(env["DLITE_HOME"], "/old")
