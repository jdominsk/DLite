"""Exercise the actual onboarding commands with a temporary login and no network."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dlite.cli import build_parser
from dlite.core.job_tracking import TrackingAccount, tracking_info
from dlite.menubar import job_tracking, remote_quota, status_sync
from dlite.tools.install_recorder import RECORDER_RELEASES


class JobTrackingTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.config = self.root / "mac"
        self.remote = self.root / "login"
        self.remote.mkdir()
        self.script = self.remote / ".dlite/bin/dlite_submit.py"
        self.login = "user1"
        self.calls = []
        self.identity = dict(machine="polaris", host="polaris.alcf.anl.gov", owner=self.login)
        for p in (patch.dict(os.environ, DLITE_HOME=str(self.config)),
                  patch.object(job_tracking, "connection_options", return_value=()),
                  patch.object(subprocess, "run", side_effect=self.ssh)):
            p.start()
            self.addCleanup(p.stop)

    def ssh(self, args, **kw):
        self.assertEqual(args[0], "/usr/bin/ssh")
        self.assertEqual(args[-1], remote_quota.LOGIN_PYTHON)
        self.calls.append(args[-2])
        with (patch.dict(os.environ, HOME=str(self.remote), DLITE_HOME=""),
              patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name=self.login)),
              redirect_stdout(StringIO()) as out):
            exec(compile(kw["input"], "<login>", "exec"), {})
        return SimpleNamespace(returncode=0, stdout=out.getvalue())

    def action(self, name, **fields):
        body = {"machine": "polaris"} if name == "check" else dict(self.identity)
        args = SimpleNamespace(source="selection", action="tracking-" + name, config_dir=self.config)
        with patch("sys.stdin", StringIO(json.dumps({**body, **fields}))):
            return status_sync.run(args)

    def test_first_login_later_and_reconsider_without_extra_remote_calls(self):
        result = self.action("check")
        self.assertEqual(result["state"], "offer")
        self.assertFalse(self.config.exists())
        self.assertFalse(list(self.remote.iterdir()))
        self.assertEqual(self.action("update")["state"], "offer")
        self.assertEqual(self.action("later")["state"], "later")
        self.assertEqual(self.action("update")["state"], "later")
        self.assertEqual(self.calls, [self.identity["host"]])
        self.assertFalse(list(self.remote.iterdir()))
        self.assertEqual(self.action("enable")["state"], "enabled")
        self.assertTrue(self.script.is_file())
        self.assertTrue((self.remote / ".dlite/operations.sqlite").is_file())
        self.assertEqual(self.action("later")["state"], "enabled")
        self.assertEqual(self.action("update")["state"], "enabled")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.action("disable")["state"], "later")
        self.assertTrue(self.script.is_file())
        self.assertEqual(self.action("check")["state"], "later")

    def test_update_requires_saved_consent_for_the_same_site_and_account(self):
        self.action("enable")
        preference = next((self.config / "job-tracking").glob("*.json"))
        settings = json.loads(preference.read_text())
        settings["release"] = RECORDER_RELEASES[-2]
        preference.write_text(json.dumps(settings))
        self.assertEqual(tracking_info(**self.identity)["state"], "update")
        self.assertEqual(self.action("update", owner="other")["state"], "offer")
        self.assertEqual(self.action("update", machine="aurora", host="aurora")["state"], "offer")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.action("update")["state"], "enabled")
        self.assertEqual(self.action("update")["state"], "enabled")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(json.loads(preference.read_text())["release"], RECORDER_RELEASES[-1])

    def test_account_change_or_custom_recorder_cannot_save_consent(self):
        for host in ("aurora", "-oProxyCommand=unsafe", "user2@polaris", "polaris.example"):
            self.assertEqual(self.action("enable", host=host)["state"], "unavailable")
        self.assertEqual(self.calls, [])
        self.login = "user2"
        self.assertEqual(self.action("enable")["state"], "unavailable")
        self.assertFalse(list(self.remote.iterdir()))
        self.login = "user1"
        self.script.parent.mkdir(parents=True)
        self.script.write_text("custom copy")
        self.assertEqual(self.action("enable")["state"], "unavailable")
        self.assertFalse(self.config.exists())
        self.assertEqual(self.script.read_text(), "custom copy")

    def test_quota_reuses_single_login_and_never_installs(self):
        reply = SimpleNamespace(returncode=0, stdout="DLITE_OWNER=user1\nuser1 User /grand 2G 5G -\n")
        with (patch.object(remote_quota, "connection_options", return_value=()),
              patch.object(remote_quota, "ssh", return_value=reply) as ssh):
            response = remote_quota.refresh_quota("polaris")
            self.assertEqual(response["state"], "ok")
            self.assertEqual(response["tracking"]["state"], "offer")
            self.assertEqual(response["tracking"]["owner"], self.login)
            ssh.assert_called_once()
        self.assertFalse(self.config.exists())
        self.assertFalse(list(self.remote.iterdir()))

    def test_cli_and_app_share_the_same_preference(self):
        parser = build_parser()
        for args, state in (([], "offer"), (["--enable-for", "user1"], "enabled")):
            command = parser.parse_args(["job-tracking", "--machine", "perlmutter", *args])
            with redirect_stdout(StringIO()) as out:
                command.func(command)
            self.assertEqual(json.loads(out.getvalue())["state"], state)
        self.assertEqual(self.action("check", machine="perlmutter")["state"], "enabled")
        self.assertEqual(self.action("check")["state"], "offer")

    def test_failed_connection_and_invalid_preferences_do_not_trigger_an_install(self):
        with patch.object(job_tracking, "_remote", side_effect=ValueError("Login failed")):
            result = self.action("check")
            self.assertEqual(result["state"], "unavailable")
            self.assertFalse(result["owner"])
        TrackingAccount(**self.identity).remember(self.config, enabled=False)
        next(self.config.rglob("*.json")).write_text("{}")
        self.assertIsNone(tracking_info(**self.identity))
        self.assertEqual(self.action("update")["state"], "unavailable")
        self.assertFalse(self.calls)
