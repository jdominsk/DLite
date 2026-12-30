"""Offline checks for site identity and managed capabilities."""
import unittest

from dlite.core.hpc_sites import (
    HOSTS, QUOTA_ROUTES, SITES, STATUS_MACHINES, catalog_machine_id, login_host, site_id,
)
from dlite.core.run_evidence import remote_location
from dlite.tools import dlite_submit


class SiteIdentityTests(unittest.TestCase):
    def test_managed_sites_match_standalone_recorder(self):
        self.assertEqual(SITES, dlite_submit.SITES)
        self.assertEqual(HOSTS, dlite_submit.HOSTS)
        self.assertEqual(set(STATUS_MACHINES.values()), set(SITES))
        self.assertEqual(set(QUOTA_ROUTES), set(SITES))

    def test_catalog_names_do_not_enable_managed_services(self):
        for alias, name in (("user@FRONTIER.olcf.ornl.gov.", "frontier"), ("flux.pppl.gov", "flux"),
                            ("laptop", "laptop"), ("aurora.example.org", "aurora.example.org")):
            with self.subTest(alias=alias):
                self.assertEqual(catalog_machine_id(alias), name)
                self.assertIsNone(site_id(alias))
                self.assertNotIn(name, HOSTS)
                self.assertNotIn(name, SITES)
                self.assertNotIn(name, QUOTA_ROUTES)
                self.assertNotIn(name, STATUS_MACHINES.values())

    def test_path_hints_keep_explicit_site_and_local_rules(self):
        for path in ("/pscratch/study", "/global/work"):
            self.assertEqual(remote_location(path, {}, catalog=True), ("perlmutter", path))
            self.assertEqual(remote_location(path, {"target_machine": "flux"}, catalog=True), ("flux", path))
        self.assertEqual(remote_location("/global-other/work", {}, catalog=True), (None, None))
        self.assertEqual(remote_location("/Users/a/input", {"host": "laptop"}, catalog=True), (None, None))

    def test_explicit_ssh_account_and_mismatched_site(self):
        row = {"path": "/work/run"}
        self.assertIsNone(login_host(row, {"machine": "aurora.alcf.anl.gov"}, "aurora"))
        for host in ("alice@aurora", "alice@my-login"):
            self.assertEqual(login_host(row, {"ssh_host": host}, "aurora"), host)
        for host in ("bob@polaris", "perlmutter.nersc.gov", "a@b@aurora", "-other"):
            with self.assertRaises(ValueError):
                login_host(row, {"ssh_host": host}, "aurora")
