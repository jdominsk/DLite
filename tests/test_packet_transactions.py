"""Check packet durability and replay against independent SQLite readers."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dlite.core.packet import import_packet
from dlite.core.repository import LiteRepository, ReadOnlyRepository


def snapshot(repo):
    # AUTOINCREMENT can advance on a conflicted insert even without a row update.
    tables = ("entity", "relation", "artifact", "metric", "note", "event", "sqlite_sequence")
    return {table: [tuple(row) for row in repo.conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in tables}


class PacketTransactionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = LiteRepository(Path(tmp.name) / "catalog.sqlite")
        self.addCleanup(self.repo.close)
        self.repo.upsert_entity(uid="run", type="simulation", name="Run")
        self.packet = Path(tmp.name) / "packet.json"
        self.packet.write_text(json.dumps({
            "schema_version": 2, "root_uid": "run",
            "entities": [
                {"uid": "run", "type": "simulation", "name": "Run", "metadata": {"case_id": "one"}},
                {"uid": "project", "type": "project", "name": "Project"},
            ],
            "relations": [{"source_uid": "run", "relation_type": "member_of", "target_uid": "project"}],
            "artifacts": [{"entity_uid": "run", "kind": "input", "path": "input.in"}],
            "metrics": [{"entity_uid": "run", "name": "step", "value": 10}],
            "notes": [{"entity_uid": "run", "markdown_text": "First observation"}],
        }))

    def persisted(self):
        with ReadOnlyRepository(self.repo.db_path) as reader:
            return snapshot(reader)

    def fail_after_note(self):
        before = self.persisted()
        add_note = self.repo.add_note

        def interrupted(**kwargs):
            add_note(**kwargs)
            pending = snapshot(self.repo)
            self.assertEqual(len(pending["entity"]), 2)
            self.assertEqual(json.loads(self.repo.get_entity("run")["metadata_json"])["case_id"], "one")
            for table in ("relation", "artifact", "metric", "note"):
                self.assertEqual(len(pending[table]), 1, table)
            self.assertEqual(self.persisted(), before)
            raise RuntimeError("interrupted after last write")

        with patch.object(self.repo, "add_note", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "interrupted after last write"):
                import_packet(self.repo, self.packet)

    def test_late_failure_rolls_back_every_table(self):
        original = self.persisted()
        self.fail_after_note()
        self.assertFalse(self.repo.conn.in_transaction)
        self.assertEqual(snapshot(self.repo), original)
        self.assertEqual(self.persisted(), original)

    def test_one_commit_and_identical_replay_writes_nothing(self):
        statements = []
        conn = self.repo.conn
        conn.set_trace_callback(statements.append)
        self.assertEqual(import_packet(self.repo, self.packet), "run")
        conn.set_trace_callback(None)
        self.assertEqual(sum(sql.strip().upper() == "COMMIT" for sql in statements), 1)
        before = self.persisted()
        self.assertEqual(len(before["note"]), 1)
        changes = conn.total_changes
        self.assertEqual(import_packet(self.repo, self.packet), "run")
        self.assertEqual(conn.total_changes, changes)
        self.assertEqual(self.persisted(), before)

    def test_caller_can_rollback_after_failed_and_successful_nested_imports(self):
        original = self.persisted()
        conn = self.repo.conn
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE entity SET description='Caller edit' WHERE uid='run'")
        pending = snapshot(self.repo)
        self.fail_after_note()
        self.assertTrue(conn.in_transaction)
        self.assertEqual(snapshot(self.repo), pending)
        import_packet(self.repo, self.packet)
        self.assertTrue(conn.in_transaction)
        self.assertEqual(len(snapshot(self.repo)["note"]), 1)
        self.assertEqual(self.persisted(), original)
        conn.rollback()
        self.assertEqual(snapshot(self.repo), original)

    def test_standalone_helpers_still_commit_after_import(self):
        import_packet(self.repo, self.packet)
        self.repo.upsert_entity(uid="other", type="simulation", name="Other")
        self.assertEqual(len(self.persisted()["entity"]), 3)
        self.repo.add_relation(source_uid="other", relation_type="member_of", target_uid="project")
        self.assertEqual(len(self.persisted()["relation"]), 2)
        self.repo.add_artifact(entity_uid="other", kind="input", path=str(self.packet))
        self.assertEqual(len(self.persisted()["artifact"]), 2)
        self.repo.add_metric(entity_uid="other", name="step", value=20)
        self.assertEqual(len(self.persisted()["metric"]), 2)
        self.repo.add_note(entity_uid="other", markdown_text="Second observation")
        self.assertEqual(len(self.persisted()["note"]), 2)
