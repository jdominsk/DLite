"""Check local routing and streamed reader dependencies without a login or scheduler."""
from pathlib import Path
import re
import shlex
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dlite.core.hpc_history import SLURM_STARTED_STATES
from dlite.core.hpc_sites import HOSTS, QUOTA_ROUTES, SITES, STATUS_MACHINES
from dlite.menubar import app_update, remote_quota, status_sync


MENUBAR = Path(__file__).resolve().parents[1] / "dlite" / "menubar"


class SiteRoutingTests(unittest.TestCase):
    def test_quota_commands_and_formats(self):
        for machine, command, output, scopes in (
            ("polaris", "LC_ALL=C myquota", "u User /grand 2G 5G -", ["User · /grand"]),
            ("aurora", "LC_ALL=C myquota; LC_ALL=C myprojectquotas",
             "u User /home 2G 5G -\np Project /flare 1T 2T -", ["Home · /home", "p · /flare"]),
            ("perlmutter", "LC_ALL=C showquota; LC_ALL=C showquota --no-default-fs --hpss || :",
             "| pscratch | 1G | 2G |\n| u usage on HPSS charged to p | 5T | 8T |", ["SCRATCH", "HPSS · p (u)"]),
        ):
            reply = SimpleNamespace(stdout=output, returncode=0)
            with (self.subTest(machine=machine), patch.object(remote_quota, "connection_options", return_value=()),
                  patch.object(remote_quota, "ssh", return_value=reply) as ssh):
                response = remote_quota.refresh_quota(machine)
                self.assertEqual([row["scope"] for row in response["quotas"]], scopes)
                host, sent = ssh.call_args.args[0]
                self.assertEqual(host, HOSTS[machine])
                self.assertTrue(sent.endswith(command))

    def test_partial_nersc_quota_survives_hpss_timeout(self):
        timeout = subprocess.TimeoutExpired("showquota", 25, output=b"| home | 1G | 2G |")
        with (patch.object(remote_quota, "connection_options", return_value=()),
              patch.object(remote_quota, "ssh", side_effect=timeout)):
            self.assertEqual(remote_quota.refresh_quota("perlmutter")["quotas"][0]["scope"], "Home")

    def test_unsupported_quota_does_not_open_a_connection(self):
        with patch.object(remote_quota, "ssh") as ssh:
            for name in ("frontier", "flux", "laptop", "my-login"):
                with self.assertRaises(ValueError):
                    remote_quota.refresh_quota(name)
            ssh.assert_not_called()

    def test_streamed_readers_load_in_isolated_python(self):
        for machine, scheduler in SITES.items():
            with self.subTest(machine=machine):
                plan = SimpleNamespace(machine=machine, pbs=scheduler == "pbs")
                request = {"source": "database", "history": "due", "prepared": []}
                source = status_sync._program(plan, [request], "refresh")
                # Load all reader definitions but stop before dispatching the batch.
                definitions, marker, _ = source.partition("\nresults = collect_batch(")
                self.assertTrue(marker)
                check = "assert callable(collect_status) and PBS_JOB_ID" if plan.pbs else (
                    f"assert callable(collect_slurm) and set(SLURM_STARTED_STATES) == {SLURM_STARTED_STATES!r}")
                program = f"{definitions}\nassert _PREPARED_SITES == {SITES!r}\n{check}"
                result = subprocess.run([sys.executable, "-I", "-S", "-B", "-"], input=program,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_swift_routes_match_dashboard_sources_and_quota_hosts(self):
        quotas = (MENUBAR / "RemoteQuota.swift").read_text()
        hosts = quotas.split("let loginHosts = [", 1)[1].split("]", 1)[0]
        self.assertEqual(dict(re.findall(r'"(\w+)":\s*"([^"]+)"', hosts)),
                         {name: HOSTS[name] for name in QUOTA_ROUTES})
        sync = (MENUBAR / "StatusSync.swift").read_text()
        sources = sync.split("enum StatusSyncSource:", 1)[1].split("\n}", 1)[0]
        self.assertEqual(set(re.findall(r"^    case (\w+)$", sources, re.M)), set(status_sync.DASHBOARD_SOURCES))
        self.assertEqual(STATUS_MACHINES, {"database": "perlmutter", "polaris": "polaris", "aurora": "aurora"})

    def test_update_detection_tracks_site_registry_in_both_paths(self):
        launcher = (MENUBAR / "launch.sh").read_text()
        paths = launcher.split("update_paths=(", 1)[1].split(")", 1)[0]
        self.assertEqual(tuple(shlex.split(paths)), app_update.UPDATE_PATHS)
        self.assertIn("dlite/core/hpc_sites.py", app_update.UPDATE_PATHS)
