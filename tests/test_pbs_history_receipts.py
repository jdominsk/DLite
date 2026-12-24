"""Only receipt-backed scheduler identities may link Polaris history to a catalog."""

from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dlite.menubar import status_sync_polaris as pbs
from dlite.tools.dlite_submit import SCHEMA


class HistoryReceiptTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, DLITE_HOME=home.name)
        env.start()
        self.addCleanup(env.stop)
        self.path = Path(home.name) / "operations.sqlite"

    def history(self, *job_ids):
        records = {jid: {"job_state": "R", "ctime": 1767358800, "stime": 1767358860,
                         "Variable_List": {"PBS_O_WORKDIR": "/grand/scan/./"}} for jid in job_ids}
        snapshot = ("person", datetime(2026, 1, 3, tzinfo=timezone.utc), records, True)
        with (patch.object(pbs, "_owner_snapshot", return_value=snapshot),
              patch("os.path.realpath", side_effect=AssertionError("No path resolution")),
              patch("os.stat", side_effect=AssertionError("No directory checks")),
              patch("os.scandir", side_effect=AssertionError("No folder scans"))):
            result = pbs.pbs_history()
        self.assertTrue(result["complete"])
        self.assertEqual([job["job_id"] for job in result["jobs"]], list(job_ids))
        return [{k: job[k] for k in ("project_uid", "target_uid", "target_kind") if k in job}
                for job in result["jobs"]]

    def receipts(self, rows):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(SCHEMA)
            defaults = dict(machine="polaris", scheduler="pbs", project="proj", uid="scan",
                            kind="pool", root="/grand/scan/", stamp="2026-01-02T13:00:00Z")
            db.executemany("""INSERT INTO submissions
                (job_id, machine, scheduler, project_uid, target_uid, target_kind, root, submitted_at)
                VALUES (:job_id, :machine, :scheduler, :project, :uid, :kind, :root, :stamp)""",
                           [dict(defaults, **row) for row in rows])

    def test_read_only_lexical_match_and_two_minute_tolerance(self):
        self.receipts([dict(job_id="1.site", root="/lus/grand/projects/scan", stamp="2026-01-02T12:58:00Z"),
                       dict(job_id="2.site", stamp="2026-01-02T08:02:00-05:00", uid="run", kind="simulation")])
        original = self.path.read_bytes()
        with patch.object(pbs.sqlite3, "connect", wraps=sqlite3.connect) as connect:
            self.assertEqual(self.history("1.site", "2.site"), [
                dict(project_uid="proj", target_uid="scan", target_kind="pool"),
                dict(project_uid="proj", target_uid="run", target_kind="simulation"),
            ])
        self.assertEqual(connect.call_args.args[0], self.path.as_uri() + "?mode=ro")
        self.assertTrue(connect.call_args.kwargs["uri"])
        self.assertEqual(self.path.read_bytes(), original)

    def test_reject_reused_ids_different_roots_and_incomplete_receipts(self):
        bad = [dict(job_id="1.other"), dict(machine="aurora"), dict(scheduler="slurm"),
               dict(root="/different"), dict(root="/grand/old/../scan"),
               dict(stamp="2026-01-02T13:02:01Z"), dict(stamp="invalid"),
               dict(stamp="2026-01-02T13:00:00"), dict(project=None), dict(uid=""), dict(kind="job")]
        ids = [f"{n}.site" for n in range(1, len(bad) + 1)]
        self.receipts([{"job_id": jid, **row} for jid, row in zip(ids, bad)])
        self.assertEqual(self.history(*ids), [{}] * len(ids))

    def test_ambiguous_receipts_do_not_link(self):
        self.receipts([dict(job_id="1.site")])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE submissions RENAME TO original")
            db.execute("CREATE TABLE submissions AS SELECT * FROM original UNION ALL SELECT * FROM original")
        self.assertEqual(self.history("1.site"), [{}])

    def test_missing_locked_or_unreadable_site_database_preserves_inventory(self):
        self.assertEqual(self.history("1.site"), [{}])
        self.assertFalse(self.path.exists())
        self.receipts([dict(job_id="1.site")])
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN EXCLUSIVE")
            self.assertEqual(self.history("1.site"), [{}])
        self.path.write_bytes(b"malformed ledger")
        self.assertEqual(self.history("1.site"), [{}])
