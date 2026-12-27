from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import plistlib
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dlite.menubar import app_update
from dlite.menubar.app_update import UPDATE_CHECKOUT, build_environment


class MenuBarInstallTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name).resolve() / "Datamak Lite User.app"
        self.current, self.newest = "a" * 40, "b" * 40
        self.stage = app_update.staged_path(self.app, self.current)
        self.log = app_update.update_folder(self.app) / "install.log"
        for bundle, revision in ((self.app, self.current), (self.stage, self.newest)):
            (bundle / "Contents").mkdir(parents=True)
            (bundle / "Contents/Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": "org.datamak.lite.menubar.user",
                "DatamakRole": "user", app_update.REVISION: revision,
            }))

    def install(self, *, wait_error=None, launch_error=None):
        argv = ["app_update.py", "--app", str(self.app), "--revision", self.current,
                "--lite-root", "/", "--python", "python3", "--apply", str(self.stage), "--wait-pid", "123"]
        output = io.StringIO()
        with (patch("sys.argv", argv), redirect_stdout(output),
              patch.object(app_update, "wait_for_exit", side_effect=wait_error),
              patch.object(app_update, "swap_bundles") as swap,
              patch.object(app_update, "command", side_effect=["", launch_error, ""]) as command):
            app_update.main()
        # No second response may be sent to the parent after the ready line.
        self.assertEqual(json.loads(output.getvalue())["state"], "ready")
        return swap, command

    def test_timeout_keeps_stage_and_log_for_retry(self):
        swap, _ = self.install(wait_error=app_update.UpdateError("parent still running"))
        swap.assert_not_called()
        self.assertTrue(self.stage.exists())
        self.assertIn("parent still running", self.log.read_text())
        self.install()
        self.assertFalse(self.stage.exists())
        log = self.log.read_text()
        self.assertIn("parent still running", log)
        self.assertIn(f"{self.current} -> {self.newest}", log)
        self.assertIn(f"Installed {self.newest}", log)

    def test_relaunch_failure_logs_rollback_and_fallback(self):
        swap, command = self.install(launch_error=app_update.UpdateError("launch refused"))
        self.assertEqual(swap.call_count, 2)
        command.assert_called_with("/usr/bin/open", str(self.app), timeout=15)
        self.assertTrue(self.stage.exists())
        log = self.log.read_text()
        self.assertIn("launch refused", log)
        self.assertIn("Rolling back", log)
        self.assertIn("Fallback launch requested", log)
        self.assertNotIn("Installed ", log)

    def test_unwritable_log_does_not_prevent_install(self):
        self.log.mkdir()
        swap, command = self.install()
        swap.assert_called_once_with(self.app, self.stage)
        command.assert_called_with("/usr/bin/open", "-n", str(self.app), timeout=15)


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
