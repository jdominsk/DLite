"""Keep generic pool receipts and their upstream catalog records intact."""
import json
import os
import tempfile
import unittest
from pathlib import Path

from dlite.adapters.pool_packet import build_pool_packet, write_pool_packet
from dlite.core.packet import import_packet
from dlite.core.repository import LiteRepository
from dlite.core.validate import has_errors, validate_packet_data


class PoolPacketTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "pool"
        self.root.mkdir()

    def test_uid_references_preserve_existing_history_and_project(self):
        packet = build_pool_packet(self.root, uid="pool", project_uid="project",
                                   uses_dataset_uid="history", relation_type="uses_history")
        self.assertFalse(has_errors(validate_packet_data(packet)))
        self.assertEqual([item["uid"] for item in packet["entities"]], ["pool"])
        self.assertTrue(all(rel["metadata"]["external_target"] for rel in packet["relations"]))
        targets = {rel["target_uid"]: rel["metadata"] for rel in packet["relations"]}
        self.assertEqual(targets["project"]["target_type"], "project")
        self.assertNotIn("target_type", targets["history"])
        path = write_pool_packet(packet, self.root)
        with LiteRepository(self.root.parent / "catalog.sqlite") as repo:
            repo.upsert_entity(uid="project", type="project", name="Study", metadata={"visibility": "private"})
            repo.upsert_entity(uid="history", type="history_file", name="Saved history", path="history.nc",
                               status="saved", scientific_status="reference", metadata={"saved_step": 77})
            before = {uid: dict(repo.get_entity(uid)) for uid in ("project", "history")}
            import_packet(repo, path)
            self.assertEqual({uid: dict(repo.get_entity(uid)) for uid in before}, before)
            links = repo.outgoing_relations(repo.get_entity("pool")["id"])
            self.assertEqual({(row["relation_type"], row["target_uid"]) for row in links},
                             {("member_of", "project"), ("uses_history", "history")})

    def test_explicit_name_and_dataset_path_define_new_records(self):
        packet = build_pool_packet(self.root, uid="pool", project_uid="new", project_name="New project",
                                   dataset_type="history_file", dataset_path="/inputs/source.nc")
        self.assertFalse(has_errors(validate_packet_data(packet)))
        records = {item["uid"]: item for item in packet["entities"]}
        self.assertEqual(records["new"]["name"], "New project")
        self.assertEqual(records["history_file_source"]["path"], "/inputs/source.nc")
        self.assertTrue(all("external_target" not in rel.get("metadata", {}) for rel in packet["relations"]))

    def test_distinct_uids_required_for_references_and_definitions(self):
        for project, dataset in (("pool", "data"), ("project", "pool"), ("same", "same")):
            with self.assertRaisesRegex(ValueError, "distinct UIDs"):
                build_pool_packet(self.root, uid="pool", project_uid=project, uses_dataset_uid=dataset)

    def test_identical_packet_keeps_existing_format_and_timestamp(self):
        packet = build_pool_packet(self.root)
        path = write_pool_packet(packet, self.root)
        compact = json.dumps(packet, sort_keys=True)
        path.write_text(compact)
        os.utime(path, (946684800, 946684800))
        modified = path.stat().st_mtime_ns
        self.assertEqual(write_pool_packet(build_pool_packet(self.root), self.root), path)
        self.assertEqual(path.read_text(), compact)
        self.assertEqual(path.stat().st_mtime_ns, modified)

    def test_different_or_invalid_sidecar_is_never_overwritten(self):
        packet = build_pool_packet(self.root)
        path = self.root / "datamak_lite.json"
        richer = {**packet, "entities": [*packet["entities"], {"uid": "run", "name": "Case", "type": "run"}]}
        for previous in (json.dumps(richer), "unfinished JSON"):
            path.write_text(previous)
            with self.assertRaisesRegex(ValueError, "--output"):
                write_pool_packet(packet, self.root)
            self.assertEqual(path.read_text(), previous)
        other = self.root / "proposed.json"
        self.assertEqual(write_pool_packet(packet, self.root, output=other), other)
        self.assertEqual(json.loads(other.read_text()), packet)
