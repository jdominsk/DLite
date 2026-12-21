from types import SimpleNamespace
import unittest

from dlite.menubar.app_update import UPDATE_CHECKOUT, build_environment


class MenuBarUpdateTest(unittest.TestCase):
    args = SimpleNamespace(lite_root="/chosen/root", python="/chosen/python")
    installed = {UPDATE_CHECKOUT: "/checkout"}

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
