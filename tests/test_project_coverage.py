import tempfile
import unittest
from pathlib import Path

from dlite.core.project_coverage import ProjectCoverage, build_project_coverage, format_project_coverage
from dlite.core.repository import LiteRepository, ReadOnlyRepository


class ProjectCoverageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = LiteRepository(Path(tmp.name) / "catalog.sqlite")
        self.addCleanup(self.repo.close)
        self.add("alpha", "project")

    def add(self, uid, kind):
        self.repo.upsert_entity(uid=uid, type=kind, name=uid.title())

    def link(self, source, target, relation="member_of"):
        self.repo.add_relation(source_uid=source, relation_type=relation, target_uid=target)

    def test_only_first_neighbors_count_and_pool_cases_are_distinct(self):
        self.add("beta", "project")
        self.add("shared", "pool")
        self.add("second", "simulation_pool")
        self.add("local", "simulation")
        self.add("foreign", "run")
        self.add("unknown", "simulation_segment")
        self.add("history", "history_file")
        self.add("distant", "run")
        for uid in ("shared", "second", "local"):
            self.link(uid, "alpha")
        self.link("shared", "beta")
        self.link("foreign", "beta")
        for uid in ("local", "foreign", "unknown"):
            self.link(uid, "shared")
        self.link("unknown", "second")
        self.link("local", "history", "uses_input")
        self.link("distant", "history", "produces")

        with ReadOnlyRepository(self.repo.db_path) as reader:
            report = build_project_coverage(reader, "alpha")
        self.assertEqual(report, ProjectCoverage(
            "alpha", legacy_fallback=False, direct_members=3, visible_members=3,
            linked_external=3, unassigned=2, pool_cases_outside=2, pool_cases_unassigned=1,
        ))
        text = format_project_coverage(report)
        self.assertIn("2 unassigned, 1 assigned elsewhere", text)
        for uid in ("beta", "unknown", "foreign", "history", "distant"):
            self.assertNotIn(uid, text.lower())

    def test_legacy_fallback_is_distinct_from_empty_shared_project(self):
        self.add("case", "simulation")
        with self.assertRaises(ValueError):
            build_project_coverage(self.repo, "case")
        legacy = build_project_coverage(self.repo, "alpha")
        self.assertEqual(legacy, ProjectCoverage("alpha", legacy_fallback=True, visible_members=1, direct_members=0))
        self.assertIn("Legacy", format_project_coverage(legacy))
        self.add("beta", "project")
        self.assertEqual(build_project_coverage(self.repo, "alpha"),
                         ProjectCoverage("alpha", legacy_fallback=False, visible_members=0, direct_members=0))
