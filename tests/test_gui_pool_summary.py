"""Pool badges and dates on the catalog-only web views."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dlite.core.repository import LiteRepository
from dlite.gui.app import render_index


class WebPoolTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        home = patch.dict(os.environ, DLITE_HOME=str(root))
        home.start()
        self.addCleanup(home.stop)
        self.db = root / "shared.sqlite"
        self.profile = root / "profile.json"
        self.profile.write_text(json.dumps({"project_uid": "p", "database": self.db.name}))
        with LiteRepository(self.db) as repo:
            for uid in ("p", "q"):
                repo.upsert_entity(uid=uid, name=uid, type="project")
            repo.upsert_entity(uid="pool", name="Scan <A>", type="pool", status="queued")
            for uid in ("p", "q"):
                repo.add_relation(source_uid="pool", relation_type="member_of", target_uid=uid)
            for uid, project, status in (("a", "p", "INTERRUPTED"), ("b", "p", "CRASHED"),
                                         ("hidden", "q", "running")):
                repo.upsert_entity(uid=uid, name=uid, type="simulation", status=status,
                                   metadata={"finished_at": "2023-11-01T00:00:00Z",
                                             "checked_at": "2023-11-03T00:00:00Z"} if project == "p" else {})
                for target in ("pool", project):
                    repo.add_relation(source_uid=uid, relation_type="member_of", target_uid=target)

    def test_scoped_pool_summary_is_consistent_and_read_only(self):
        before = self.db.read_bytes()
        with patch("subprocess.Popen") as proc:
            home = render_index(self.profile)
            detail = render_index(self.profile, selected_uid="pool")
            proc.assert_not_called()
        for page in (home, detail):
            self.assertIn('status-mixed">Mixed</span>', page)
            self.assertIn("2 total · 0 stale · 0 dismissed", page)
            self.assertIn("CRASHED <strong>1</strong>", page)
            self.assertIn("INTERRUPTED <strong>1</strong>", page)
            self.assertIn("2023-11-01T00:00:00Z", page)
            self.assertNotIn("running <strong>", page)
        self.assertIn('href="/?entity=pool">Scan &lt;A&gt;', home)
        self.assertIn("Recorded pool status · queued", detail)
        self.assertIn("Last status check</dt><dd>2023-11-03T00:00:00Z", detail)
        self.assertEqual(before, self.db.read_bytes())

    def test_individual_activity_and_badge_title(self):
        detail = render_index(self.profile, selected_uid="a")
        self.assertIn("Last activity</dt><dd>2023-11-01T00:00:00Z", detail)
        self.assertIn("Last status check</dt><dd>2023-11-03T00:00:00Z", detail)
        self.assertIn("Last catalog change", detail)
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="a", name="a", type="simulation", status="CRASHED")
        self.assertIn('status-attention">Crashed</span>', render_index(self.profile))

    def test_project_and_empty_pool_pages_skip_simulation_evidence(self):
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="empty", name="No cases", type="project")
            repo.add_relation(source_uid="pool", relation_type="member_of", target_uid="empty")
        with patch("dlite.gui.app.catalog_runs") as load:
            render_index(self.profile, view="project")
            self.profile.write_text(json.dumps({"project_uid": "empty", "database": self.db.name}))
            self.assertNotIn("Simulation pools (", render_index(self.profile))
            self.assertIn('status-queued">queued</span>', render_index(self.profile, selected_uid="pool"))
            load.assert_not_called()
