"""Exercise the desktop's local diagnosis and recovery with simulated SSH replies."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dlite.core.agent_read import find_projects
from dlite.core.attempt_history import attempt_history
from dlite.core.doctor import diagnose
from dlite.core.project_metadata import STATUS_SYNC_OBSERVATION
from dlite.core.repository import LiteRepository, ReadOnlyRepository
from dlite.core.user_config import register_project_profile
from dlite.menubar import status_sync


class DesktopRecoveryTests(unittest.TestCase):
    def test_expired_sign_in_then_refresh_only_the_selected_project(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        home = patch.dict(os.environ, clear=True, HOME=str(root), CODEX_HOME=str(root / ".codex"),
                          DLITE_HOME=str(root / ".dlite"))
        home.start()
        self.addCleanup(home.stop)
        now = datetime.now(timezone.utc)
        old = now - timedelta(days=2)
        prior = dict(local_status="PENDING", job_state="PENDING", job_id="123", observed_at=old.isoformat())
        for uid in ("first", "second"):
            folder = root / uid
            folder.mkdir()
            profile = folder / "profile.json"
            profile.write_text(json.dumps(dict(project_uid=uid, project_name="Twin", database="catalog.sqlite")))
            register_project_profile(profile, workspace=folder)
            with LiteRepository(folder / "catalog.sqlite") as repo:
                repo.upsert_entity(uid=uid, type="project", name="Twin")
                repo.upsert_entity(uid="pool", type="pool", name="Pool", path=f"/pscratch/{uid}/pool.db")
                repo.upsert_entity(uid="run", type="simulation", name="Run", status="PENDING",
                                   path=f"/pscratch/{uid}", metadata={"case_id": "worker", STATUS_SYNC_OBSERVATION: prior})
                for child, parent in (("pool", uid), ("run", uid), ("run", "pool")):
                    repo.add_relation(source_uid=child, relation_type="member_of", target_uid=parent)
                with repo.conn:
                    repo.conn.execute("UPDATE entity SET updated_at = ?", (old.strftime("%Y-%m-%d %H:%M:%S"),))

        self.assertTrue(find_projects("Twin")["ambiguous"])
        other, selected = (root / uid / "catalog.sqlite" for uid in ("first", "second"))
        untouched, before = other.read_bytes(), selected.read_bytes()
        plan = status_sync.resolve_plan("second", run_uid="run")
        self.assertEqual([p.path for p in plan.pools], ["/pscratch/second/pool.db"])
        worker = dict(pool_path=plan.pools[0].path, case_id="worker", status="CLAIMED", job_id="123",
                      job_state="RUNNING", status_at=now.isoformat(), observed_at=now.isoformat())
        reply = dict(checked=1, skipped=0, unreadable_pools=0, observations=[worker])
        with (patch.object(status_sync, "connection_options", return_value=()),
              patch.object(status_sync.subprocess, "run", side_effect=[
                  CompletedProcess([], 255, stderr="Permission denied (publickey)."),
                  CompletedProcess([], 0, stdout=json.dumps(reply)),
              ]) as ssh):
            expired = status_sync.check(plan)
            self.assertEqual(expired["state"], "connect_required")
            report = diagnose("second", sign_in_required=True)
            checks = {item["key"]: item for item in report["checks"]}
            self.assertFalse(report["live_checked"])
            self.assertEqual(checks["observations"]["state"], "attention")
            self.assertEqual(checks["connection"]["state"], "attention")
            self.assertIn("sign in", checks["connection"]["action"])
            ssh.assert_called_once()
            preview = status_sync.check(plan)["preview"]
        self.assertEqual(selected.read_bytes(), before)
        saved = status_sync.apply_status_sync(plan, preview)
        self.assertEqual((saved["selected_status"], saved["recorded"]), ("RUNNING", 1))
        self.assertEqual(status_sync.apply_status_sync(plan, preview)["recorded"], 0)
        with ReadOnlyRepository(selected) as repo:
            row = repo.get_entity("run")
            self.assertEqual(row["status"], "RUNNING")
            self.assertEqual([a["job_id"] for a in attempt_history(repo.conn, row["id"])], ["123"])
        states = {item["key"]: item["state"] for item in diagnose("second")["checks"]}
        self.assertEqual(states["observations"], "ok")
        self.assertEqual(other.read_bytes(), untouched)
