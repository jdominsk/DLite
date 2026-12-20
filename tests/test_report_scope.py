"""Project boundaries in the direct and recursive sections of entity reports."""
import tempfile
import unittest
from pathlib import Path

from dlite.core.report import render_entity_report
from dlite.core.repository import LiteRepository


class ReportScopeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = LiteRepository(Path(tmp.name) / "catalog.sqlite")
        self.addCleanup(self.repo.close)
        self.repo.upsert_entity(uid="beta", type="project", name="Beta")

    def link(self, source, relation, target):
        self.repo.add_relation(source_uid=source, relation_type=relation, target_uid=target)

    def test_legacy_fallback_requires_a_matching_project(self):
        self.repo.upsert_entity(uid="old", type="simulation", name="Legacy")
        self.assertIn("Legacy", render_entity_report(self.repo, "old", project_uid="beta"))
        with self.assertRaisesRegex(ValueError, "(?i)project"):
            render_entity_report(self.repo, "old", project_uid="missing")

        self.repo.upsert_entity(uid="pool", type="pool", name="New pool")
        self.link("pool", "member_of", "beta")
        self.link("old", "member_of", "pool")
        for uid in ("old", "absent"):
            with self.assertRaisesRegex(ValueError, "Unknown entity in project"):
                render_entity_report(self.repo, uid, project_uid="beta")
        pool = render_entity_report(self.repo, "pool", project_uid="beta")
        self.assertIn("Relations outside project scope omitted", pool)
        self.assertNotIn("old", pool)
        self.link("old", "references", "beta")
        project = render_entity_report(self.repo, "beta", project_uid="beta")
        self.assertIn("`pool` --member_of--> `beta`", project)
        self.assertNotIn("old", project)

    def test_direct_and_nested_relations_stop_at_project_boundary(self):
        self.repo.upsert_entity(uid="alpha", type="project", name="Alpha")
        for uid in ("chart", "data", "run", "beyond", "private_input", "private_run", "private_note"):
            self.repo.upsert_entity(uid=uid, type="dataset", name=uid.title())
            self.link(uid, "member_of", "alpha" if uid.startswith("private") else "beta")
        self.link("chart", "member_of", "alpha")
        self.link("chart", "plots", "data")
        self.link("private_note", "describes", "chart")
        self.link("data", "uses_input", "private_input")
        self.link("private_input", "derived_from", "beyond")
        self.link("private_run", "produces", "data")
        self.link("run", "generated", "data")
        self.link("data", "references", "chart")

        report = render_entity_report(self.repo, "chart", project_uid="beta")
        self.assertIn("`chart` --member_of--> `beta`", report)
        self.assertIn("`run` --generated--> `data`", report)
        self.assertIn("already shown", report)
        self.assertIn("Relations outside project scope omitted", report)
        self.assertIn("Dependencies outside project scope omitted", report)
        for hidden in ("private", "alpha", "beyond"):
            self.assertNotIn(hidden, report.lower())

        full = render_entity_report(self.repo, "chart")
        for uid in ("alpha", "private_note", "private_run", "private_input", "beyond"):
            self.assertIn(uid, full)
        self.assertNotIn("omitted", full)
