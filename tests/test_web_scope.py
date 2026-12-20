"""Check profile-scoped web views without starting a server or contacting a scheduler."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dlite.core.db import init_db
from dlite.core.project_read import resolve_catalog
from dlite.core.repository import LiteRepository
from dlite.gui import app
from tests.benchmarks.catalog import seed_catalog


class WebScopeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = patch.dict(os.environ, DATAMAK_HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        self.beta = seed_catalog(self.root, 5)
        self.alpha = self.root / "alpha" / "profile.json"
        self.database = self.root / "shared.sqlite"

    def test_shared_pool_hides_foreign_relations_in_both_directions(self):
        with LiteRepository(self.database) as repo:
            repo.add_relation(source_uid="scan", relation_type="member_of", target_uid="alpha")
            repo.add_relation(source_uid="control", relation_type="member_of", target_uid="scan")
        page = app.render_index(self.database, profile_path=self.beta, selected_uid="scan")
        self.assertIn("<code>case_00001</code>", page)
        self.assertIn("<code>beta</code>", page)
        self.assertNotIn("Alpha", page)
        self.assertNotIn("Control", page)
        with self.assertRaises(KeyError):
            app.render_index(self.beta, selected_uid="control")
        self.assertIn("<h2>Database</h2>", app.render_index(self.database, view="project"))

    def test_artifact_and_scheduler_require_visible_entity(self):
        with LiteRepository(self.database) as repo:
            artifact_id = str(repo.add_artifact(entity_uid="chart", kind="figure_png", path=str(self.root / "plot.png")))
        alpha, beta = resolve_catalog(self.alpha), resolve_catalog(self.beta)
        with self.assertRaises(KeyError):
            app._load_artifact_for_preview(alpha, artifact_id)
        self.assertEqual(app._load_artifact_for_preview(beta, artifact_id)["kind"], "figure_png")
        with patch.object(app, "_check_perlmutter_slurm_status") as check:
            self.assertEqual(app._check_remote_status(alpha, "case_00003")["state"], "error")
            check.assert_not_called()
            app._check_remote_status(beta, "case_00003")
            check.assert_called_once()

    def test_server_selection_is_fixed_and_mismatched_profiles_fail(self):
        source = resolve_catalog(self.beta)
        with self.assertRaises(ValueError):
            app.render_index(self.beta, profile_path=self.alpha)
        with self.assertRaises(ValueError):
            app.render_index(init_db(self.root / "other.sqlite"), profile_path=self.beta)
        self.beta.write_text(self.alpha.read_text())
        page = app._render_index(source, selected_uid=None, view="project", lineage_sort=None)
        self.assertIn("<h2>Beta</h2>", page)

    def test_missing_database_is_never_initialized(self):
        missing = self.root / "missing" / "catalog.sqlite"
        with patch.object(app, "ThreadingHTTPServer") as server:
            with self.assertRaises((OSError, ValueError)):
                app.serve(missing)
            server.assert_not_called()
        self.assertFalse(missing.parent.exists())
