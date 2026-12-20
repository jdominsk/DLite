"""Destination conflicts, protected observations and packet entry points."""
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dlite.adapters.pool_packet import build_pool_packet
from dlite.cli import build_parser
from dlite.core.db import DEFAULT_SCHEMA
from dlite.core.packet import import_packet
from dlite.core.repository import LiteRepository
from dlite.core.sync import PacketValidationError, planned_packet_path, sync_and_import_packet


class PacketIntegrityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = LiteRepository(self.root / "catalog.sqlite")
        self.addCleanup(self.repo.close)
        self.path = self.root / "packet.json"
        self.run = {"uid": "run", "type": "simulation", "name": "Run"}

    def write(self, *entities, **sections):
        packet = {"schema_version": 2, "entities": entities, **sections}
        self.path.write_text(json.dumps(packet))
        return self.path

    def test_replay_preserves_review_and_observation_even_after_reopening(self):
        for reopened in (False, True):
            metadata = {
                "remote_status_sync": {"local_status": "failed", "job_id": "42", "observed_at": "2026-01-02"},
                "status_review": {"decision": "put_aside", "status": "failed", "job_id": "42"},
                "scheduler": {"job_id": "42"}, "saved_step": 500,
            }
            if reopened:
                metadata["status_review"]["reopened_at"] = "2026-01-03"
            else:
                metadata["status_disposition"] = "put_aside"
            self.repo.upsert_entity(**self.run, status="failed", scientific_status="suspect",
                                    description="Preserve", path="/simulation", metadata=metadata)
            older = {
                "status_review": {"decision": "accepted_failure"}, "status_disposition": "accepted_failure",
                "remote_status_sync": {"local_status": "running"}, "scheduler": {"job_id": "2"},
                "last_status_check_utc": "2026-01-01", "job_id": "2", "new_field": "useful",
            }
            self.write({**self.run, "status": "running", "scientific_status": "candidate", "metadata": older})
            import_packet(self.repo, self.path)
            row = self.repo.get_entity("run")
            self.assertEqual((row["status"], row["scientific_status"], row["path"], row["description"]),
                             ("failed", "suspect", "/simulation", "Preserve"))
            self.assertEqual(json.loads(row["metadata_json"]), {**metadata, "new_field": "useful"})

    def test_ordinary_sidecar_updates_and_partial_replay(self):
        self.repo.upsert_entity(**self.run, status="prepared", path="/original", metadata={"code": "test"})
        import_packet(self.repo, self.write({**self.run, "status": "success", "scientific_status": "reference",
                                           "metadata": {"saved_step": 12}}))
        import_packet(self.repo, self.write({**self.run, "status": "prepared", "metadata": {}}))
        row = self.repo.get_entity("run")
        self.assertEqual((row["status"], row["scientific_status"], row["path"]), ("success", "reference", "/original"))
        self.assertEqual(json.loads(row["metadata_json"]), {"code": "test", "saved_step": 12})

    def test_scheduler_evidence_advances_only_with_a_newer_observation(self):
        def observation(job_id, hour):
            return {"scheduler": {"current_job_id": job_id, "checked_at": f"2026-01-02T{hour}:00:00Z"}}

        self.repo.upsert_entity(**self.run, status="RUNNING", scientific_status="reference",
                                metadata=observation("2", "14"))
        original = dict(self.repo.get_entity("run"))
        for status, metadata in (("failed", observation("1", "13")), ("PREPARED", {"job_id": "other"})):
            import_packet(self.repo, self.write({**self.run, "status": status, "metadata": metadata,
                                               "scientific_status": "CANDIDATE"}))
            self.assertEqual(dict(self.repo.get_entity("run")), original)
        import_packet(self.repo, self.write({**self.run, "status": "success", "metadata": observation("2", "15")}))
        row = self.repo.get_entity("run")
        self.assertEqual(row["status"], "success")
        self.assertEqual(json.loads(row["metadata_json"]), observation("2", "15"))

    def test_missing_external_or_conflicting_uid_never_changes_the_catalog(self):
        self.repo.upsert_entity(**self.run, status="failed", path="/original", scientific_status="suspect")
        original = dict(self.repo.get_entity("run"))
        extra = {"uid": "new", "name": "New", "type": "pool"}
        for change in ({"type": "dataset"}, {"path": "/other"}, {"scientific_status": "reference"}):
            with self.assertRaisesRegex(ValueError, "run"):
                import_packet(self.repo, self.write(extra, {**self.run, **change}))
        relation = {"source_uid": "run", "relation_type": "uses_input", "target_uid": "absent",
                    "metadata": {"external_target": True}}
        with self.assertRaisesRegex(ValueError, "absent"):
            import_packet(self.repo, self.write(extra, self.run, relations=[relation]))
        with self.assertRaisesRegex(ValueError, "project"):
            self.path.write_text(json.dumps(build_pool_packet(self.root, uid="new", project_uid="run")))
            import_packet(self.repo, self.path)
        self.assertEqual([dict(r) for r in self.repo.list_entities()], [original])

    def test_direct_import_rejects_undeclared_sources_and_duplicate_definitions(self):
        self.repo.upsert_entity(**self.run)
        pool = {"uid": "p", "name": "Pool", "type": "pool"}
        relation = {"source_uid": "run", "relation_type": "member_of", "target_uid": "p"}
        with self.assertRaisesRegex(ValueError, "source_uid"):
            import_packet(self.repo, self.write(pool, relations=[relation]))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            import_packet(self.repo, self.write(pool, pool))
        self.assertEqual(len(self.repo.list_entities()), 1)

    def test_legacy_conversion_rolls_back_with_failed_packet(self):
        path = self.root / "legacy.sqlite"
        with sqlite3.connect(path) as conn:
            conn.executescript(DEFAULT_SCHEMA.read_text())
            conn.execute("INSERT INTO entity(uid, type, name) VALUES('study', 'campaign', 'Study')")
        with LiteRepository(path) as repo:
            project = {"uid": "study", "name": "Study", "type": "campaign"}
            with self.assertRaisesRegex(ValueError, "missing"):
                import_packet(repo, self.write(project, schema_version=1, relations=[{
                    "source_uid": "study", "relation_type": "uses_input", "target_uid": "missing",
                    "metadata": {"external_target": True},
                }]))
            self.assertEqual(repo.project_entity_type, "campaign")
            self.assertEqual(repo.get_entity("study")["type"], "campaign")
            import_packet(repo, self.write(project, schema_version=1))
            self.assertEqual(repo.get_entity("study")["type"], "project")

    def test_remote_cache_keeps_last_receipt_on_failure_and_rejects_relative_paths(self):
        # Only the local cache and a mock transport are used.
        remote = "example:/data/datamak_lite.json"
        cache = planned_packet_path(self.repo.db_path, remote)
        cache.parent.mkdir()
        cache.write_text("previous receipt")

        def transfer(command, **kwargs):
            Path(command[-1]).write_bytes(self.path.read_bytes())

        with patch("dlite.core.sync.subprocess.run", side_effect=transfer):
            self.write(self.run, artifacts=[{"entity_uid": "run", "kind": "input", "path": "input.in"}])
            with self.assertRaisesRegex(PacketValidationError, "Relative path"):
                sync_and_import_packet(self.repo, remote)
            self.assertEqual(cache.read_text(), "previous receipt")
            self.write(self.run, relations=[{"source_uid": "run", "relation_type": "uses_input",
                                            "target_uid": "missing", "metadata": {"external_target": True}}])
            with self.assertRaisesRegex(PacketValidationError, "missing"):
                sync_and_import_packet(self.repo, remote)
            self.assertEqual(cache.read_text(), "previous receipt")
            self.assertEqual(self.repo.list_entities(), [])
            self.write({**self.run, "path": "host:/data/run"}, artifacts=[
                {"entity_uid": "run", "kind": "external", "path": "datafed:collection/record"},
            ])
            self.assertEqual(sync_and_import_packet(self.repo, remote), ("run", cache))
            self.assertEqual(cache.read_bytes(), self.path.read_bytes())
            row = self.repo.get_entity("run")
            self.assertEqual(row["path"], "host:/data/run")
            self.assertEqual(self.repo.artifacts_for_entity(row["id"])[0]["path"], "datafed:collection/record")

    def test_cli_import_into_empty_file(self):
        database = self.root / "empty.sqlite"
        database.touch()
        args = build_parser().parse_args(["import-packet", str(database), str(self.write(self.run))])
        with redirect_stdout(io.StringIO()):
            args.func(args)
        with LiteRepository(database) as repo:
            self.assertEqual(repo.get_entity("run")["type"], "simulation")

    def test_cli_reports_conflicts_without_overwriting_or_printing_a_traceback(self):
        self.repo.upsert_entity(**self.run)
        self.write({**self.run, "type": "dataset"})
        sidecar = self.root / "datamak_lite.json"
        sidecar.write_text("original")
        parser = build_parser()
        for cmd in (["import-packet", str(self.repo.db_path), str(self.path)],
                    ["sync-packet", str(self.repo.db_path), str(self.path)],
                    ["create-pool-packet", str(self.root)]):
            args = parser.parse_args(cmd)
            error = io.StringIO()
            with redirect_stderr(error), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as stop:
                args.func(args)
            self.assertEqual(stop.exception.code, 1)
            self.assertIn("ERROR:", error.getvalue())
            self.assertNotIn("Traceback", error.getvalue())
        self.assertEqual(sidecar.read_text(), "original")
        self.assertEqual(self.repo.get_entity("run")["type"], "simulation")
