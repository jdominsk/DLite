"""Exercise the cache, folder action boundary and insert-only recovery on disposable catalogs."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dlite.core.folder_recovery import apply_folder, inspect_folders
from dlite.core.hpc_history import history_store, list_folders, review_folders, save_history
from dlite.core.repository import LiteRepository, ReadOnlyRepository
from dlite.core.user_config import save_user_index
from dlite.menubar import folder_actions, status_sync
from dlite.menubar.folder_inspection import _path, inspect_folder


class FolderRecoveryTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.config = Path(home.name).resolve()
        self.db = self.config / "project.sqlite"
        self.root = "/grand/study"
        self.register()
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="study", type="project", name="Study")
        self.job = dict(job_id="7.server", owner="a", state="R", submitted_at="2026-01-01T01:00:00Z",
                        started_at="2026-01-01T01:01:00Z", path=self.root, source="pbs_workdir")
        self.packet = dict(root=self.root, project_uid="study", issues=[], targets=[
            dict(uid="scan", name="Scan", kind="pool", path=self.root, pool_db=self.root + "/pool.db"),
            dict(uid="one", name="One", kind="simulation", pool_uid="scan", case_id="a", job_id="7.server",
                 path=self.root + "/a", input_path="a/input.toml"),
            dict(uid="two", name="Two", kind="simulation", pool_uid="scan", case_id="b", path=self.root + "/b")])

    def register(self, **extra):
        save_user_index({"schema_version": 1, "projects": [dict(uid="study", database=str(self.db), **extra)]},
                        self.config)

    def save(self, *jobs, owner="a", day=2, complete=True, machine="polaris"):
        save_history(self.config, dict(machine=machine, owner=owner, checked_at=f"2026-01-{day:02}T00:00:00Z",
                                       complete=complete, jobs=list(jobs)))

    def check(self):
        def read(machine, owner, paths):
            self.assertEqual((machine, owner, paths), ("polaris", "a", [self.root]))
            return [self.packet]
        return inspect_folders(self.config, ["1"], read)["previews"][0]

    def test_group_deduplicate_state_changes_and_preserve_partial_history(self):
        with patch.object(folder_actions, "_remote", side_effect=AssertionError("Unexpected SSH")):
            self.assertEqual(list_folders(self.config)["folders"], [])
            self.assertFalse((self.config / "folder_history.sqlite").exists())
            self.save(self.job, dict(self.job, job_id="8.server"), dict(self.job, job_id="9.server", path=None))
            self.save(self.job)
            self.save(dict(self.job, state="F"), day=3, complete=False)
            result = list_folders(self.config)
            self.assertEqual(len(result["jobs"]), 3)
            self.assertIn("incomplete", result["message"])
            self.assertEqual(len(result["folders"]), 1)
            self.assertCountEqual(result["folders"][0]["job_ids"], ["7.server", "8.server"])
            with history_store(self.config) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM job_states").fetchone()[0], 4)
            for action in ("seen", "later"):
                self.assertEqual(review_folders(self.config, ["1"], action)["folders"][0]["state"], action)
            review_folders(self.config, ["1"], "ignore")
            self.save(dict(self.job, job_id="10.server"), day=4)
            self.assertFalse(list_folders(self.config)["folders"])
            self.save(dict(self.job, job_id="10.server", target_uid="scan", project_uid="study", target_kind="pool"),
                      day=5)
            self.assertEqual(list_folders(self.config)["folders"][0]["state"], "new")
            self.save(dict(self.job, owner="b"), owner="b", day=6)
            self.assertEqual([x["owner"] for x in list_folders(self.config)["jobs"]], ["b"])
            with self.assertRaises(ValueError):
                self.check()

    def test_replay_finished_jobs_after_seen_ignore_and_recovery(self):
        jobs = [dict(self.job, job_id=f"{n}.server", path=f"/grand/work/{n}", state="F",
                     ended_at="2026-01-01T02:00:00Z") for n in range(1, 4)]
        self.save(*jobs, self.job)
        review_folders(self.config, ["1"], "seen")
        review_folders(self.config, ["2"], "later")
        review_folders(self.config, ["3"], "ignore")
        token = inspect_folders(self.config, ["4"], lambda *_: [self.packet])["previews"][0]["token"]
        apply_folder(self.config, "4", token, "study")
        def stored():
            with history_store(self.config) as db:
                return [list(map(tuple, db.execute(f"SELECT * FROM {table} ORDER BY id")))
                        for table in ("hpc_jobs", "folder_review")] + [
                            list(map(tuple, db.execute("SELECT * FROM job_states ORDER BY job, checked_at")))]
        snapshot = stored()
        self.assertEqual([len(table) for table in snapshot], [4, 4, 4])
        before = self.db.read_bytes()
        self.save(*jobs, self.job, day=3)
        self.save(*jobs, self.job, day=4)
        self.assertEqual(stored(), snapshot)
        result = list_folders(self.config)
        self.assertCountEqual([f["state"] for f in result["folders"]], ["seen", "later"])
        self.assertCountEqual([j["job_id"] for j in result["jobs"]], ["1.server", "2.server", "3.server", "7.server"])
        self.assertEqual(before, self.db.read_bytes())

    def test_preview_is_read_only_confirmation_links_only_claimed_case(self):
        before = self.db.read_bytes()
        self.save(self.job)
        result = self.check()
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(len(result["additions"]), 3)
        self.assertEqual(result["links"], ["7.server → one"])
        for project, token in [("another", result["token"]), ("study", "forged")]:
            with self.assertRaises(ValueError):
                apply_folder(self.config, "1", token, project)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(apply_folder(self.config, "1", result["token"], "study")["recorded"], 4)
        with self.assertRaises(ValueError):
            apply_folder(self.config, "1", result["token"], "study")
        self.assertEqual(list_folders(self.config)["folders"], [])
        with ReadOnlyRepository(self.db) as repo:
            self.assertEqual(len(repo.list_entities(project_uid="study")), 4)
            self.assertEqual(repo.get_entity("two")["status"], "unknown")
            self.assertEqual(repo.get_entity("one")["status"], "unknown")
            for uid in ("scan", "one", "two"):
                info = json.loads(repo.get_entity(uid)["metadata_json"])
                self.assertEqual((info["target_machine"], info["machine"]), ("polaris", "polaris"))
                self.assertNotIn("job_id", info)
            events = repo.conn.execute("SELECT * FROM event").fetchall()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["entity_id"], repo.get_entity("one")["id"])
            self.assertEqual(events[0]["event_type"], "hpc_job_link")
            self.assertEqual(json.loads(events[0]["metadata_json"])["job_id"], "7.server")
            self.assertEqual(repo.conn.execute("SELECT path FROM artifact").fetchone()[0], self.root + "/pool.db")

    def test_existing_case_unchanged_and_scoping_preserved(self):
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="one", type="run", name="Original", path=self.root + "/a",
                               status="interrupted", metadata={"machine": "polaris", "case_id": "a", "restart": "saved"})
            before = dict(repo.get_entity("one"))
        self.save(self.job)
        result = self.check()
        self.assertEqual(result["existing"], ["one"])
        apply_folder(self.config, "1", result["token"], "study")
        with ReadOnlyRepository(self.db) as repo:
            self.assertEqual(before, dict(repo.get_entity("one")))
            self.assertEqual(len(repo.list_entities(project_uid="study")), 4)

    def test_conflicting_catalog_after_preview_and_unknown_project(self):
        self.save(self.job)
        token = self.check()["token"]
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="different", type="run", name="Other", path=self.root + "/b",
                               metadata={"machine": "polaris"})
        before = self.db.read_bytes()
        with self.assertRaises(ValueError):
            apply_folder(self.config, "1", token, "study")
        self.assertNotIn("token", self.check())
        self.assertEqual(self.db.read_bytes(), before)
        self.register(visibility="private")
        self.assertNotIn("token", self.check())
        self.assertFalse(list_folders(self.config)["projects"])

    def test_grand_aliases_group_together_and_registration_expires_preview(self):
        physical = "/lus/grand/projects/study"
        self.save(dict(self.job, job_id="5.server", path=physical), dict(self.job, path=physical),
                  dict(self.job, job_id="6.server"))
        inventory = list_folders(self.config)
        folder, = inventory["folders"]
        self.assertEqual(folder["path"], physical)
        self.assertNotIn("catalog_targets", folder)
        self.assertNotIn("project_uid", folder)
        self.assertCountEqual(folder["job_ids"], ["5.server", "7.server", "6.server"])
        self.assertCountEqual([j["path"] for j in inventory["jobs"]], [physical, physical, self.root])
        self.packet = json.loads(json.dumps(self.packet).replace(self.root, physical))
        self.root = physical
        token = self.check()["token"]
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="scan", type="pool", name="Original", path="/grand/study/pool.db",
                               metadata={"machine": "polaris", "job_id": "5.server"})
        updated = list_folders(self.config)
        self.assertEqual(updated["folders"], [])
        self.assertEqual(updated["jobs"], inventory["jobs"])
        before = self.db.read_bytes()
        with self.assertRaisesRegex(ValueError, "folder list changed"):
            inspect_folders(self.config, ["1"], lambda *_: self.fail("Unexpected inspection"))
        with self.assertRaisesRegex(ValueError, "folder list changed"):
            apply_folder(self.config, "1", token, "study")
        self.assertEqual(before, self.db.read_bytes())

    def test_only_simulation_and_pool_paths_suppress_suggestions_independently_of_job_ids(self):
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="run", type="simulation", name="Known", path="/lus/grand/projects/known/input.toml",
                               metadata={"machine": "polaris"})
            repo.upsert_entity(uid="job", type="job", name="Job only", path=self.root,
                               metadata={"machine": "polaris", "job_id": "7.server"})
            repo.upsert_entity(uid="other", type="pool", name="Another site", path=self.root,
                               metadata={"machine": "aurora"})
        self.save(self.job, dict(self.job, job_id="8.server", path="/grand/known"),
                  dict(self.job, job_id="9.server", path="/grand/known/child"))
        result = list_folders(self.config)
        self.assertCountEqual([j["job_id"] for j in result["jobs"]], ["7.server", "8.server", "9.server"])
        self.assertEqual({f["path"]: f["job_ids"] for f in result["folders"]},
                         {self.root: ["7.server"], "/grand/known/child": ["9.server"]})
        # A scheduler record at the path is not a simulation or a pool.
        self.assertEqual(len(self.check()["additions"]), 3)

    def test_reused_scheduler_id_is_ambiguous_and_wrong_paths_are_rejected(self):
        self.save(self.job, dict(self.job, submitted_at="2026-01-01T00:00:00Z"))
        self.assertNotIn("token", self.check())
        self.packet["targets"][1]["path"] = "/grand/another"
        self.assertNotIn("token", self.check())
        with self.assertRaises(ValueError):
            inspect_folders(self.config, ["/other"], None)

    def test_known_jobs_do_not_alert_receipt_can_link_new_pool(self):
        with LiteRepository(self.db) as repo:
            repo.upsert_entity(uid="run", type="run", name="Known", path="/grand/known",
                               metadata={"machine": "polaris", "job_id": "1.server"})
        self.save(dict(self.job, job_id="1.server", path="/grand/known"),
                  dict(self.job, job_id="3.server", path="/grand/known", target_uid="run",
                       target_kind="simulation", project_uid="study"))
        self.assertFalse(list_folders(self.config)["folders"])
        self.save(dict(self.job, target_uid="scan", target_kind="pool", project_uid="study"))
        item, = list_folders(self.config)["folders"]
        result, = inspect_folders(self.config, [item["id"]], lambda *args: [self.packet])["previews"]
        self.assertCountEqual(result["links"], ["7.server → scan", "7.server → one"])

    def test_preexisting_worker_link_does_not_repeat_or_hide_a_new_pool_receipt(self):
        with LiteRepository(self.db) as repo, repo.conn as db:
            repo.upsert_entity(uid="one", type="simulation", name="Known case", path=self.root + "/a",
                               metadata={"machine": "aurora", "case_id": "a"})
            db.execute("INSERT INTO event(entity_id,event_type,metadata_json) VALUES(?,'hpc_job_link',?)",
                       (repo.get_entity("one")["id"], json.dumps(dict(machine="aurora", job_id="7.server",
                                                                      owner="a", submission_path=self.root))))
        self.save(dict(self.job, target_uid="scan", target_kind="pool", project_uid="study"), machine="aurora")
        preview, = inspect_folders(self.config, ["1"], lambda *_: [self.packet])["previews"]
        self.assertEqual(preview["links"], ["7.server → scan"])
        apply_folder(self.config, "1", preview["token"], "study")
        with ReadOnlyRepository(self.db) as repo:
            targets = [row[0] for row in repo.conn.execute(
                "SELECT uid FROM event JOIN entity ON event.entity_id=entity.id WHERE event_type='hpc_job_link'")]
            self.assertCountEqual(targets, ["scan", "one"])

    def test_dashboard_stream_inspects_only_on_request_and_requires_current_owner(self):
        root = self.config / "run"
        root.mkdir()
        (root / "datamak_lite.json").write_text(json.dumps({"root_uid": "single", "entities": [
            dict(uid="single", type="simulation", name="Case", path=str(root))]}))
        self.save(dict(self.job, path=str(root)))
        def login(argv, **kw):
            output = StringIO()
            with redirect_stdout(output):
                exec(kw["input"], {"__package__": None})
            return SimpleNamespace(returncode=0, stdout=output.getvalue())
        args = SimpleNamespace(config_dir=self.config, source="polaris", action="folder-inspect")
        with patch.object(folder_actions, "connection_options", return_value=()), \
                patch("subprocess.run", side_effect=login) as ssh, \
                patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name="b")) as account, \
                patch("dlite.core.run_evidence.LOCAL_PATH_PREFIXES", ()):
            with patch("sys.stdin", StringIO('{"ids":["1"]}')):
                self.assertEqual(status_sync.run(args)["state"], "unavailable")
            account.return_value = SimpleNamespace(pw_name="a")
            with patch("sys.stdin", StringIO('{"ids":["1"]}')):
                preview, = status_sync.run(args)["previews"]
            self.assertIsNone(preview["project_uid"])
            self.assertEqual(preview["links"], [])
            args.action = "folder-apply"
            payload = json.dumps(dict(id="1", token=preview["token"], project_uid="study"))
            with patch("sys.stdin", StringIO(payload)):
                self.assertEqual(status_sync.run(args)["recorded"], 1)
            self.assertEqual(ssh.call_count, 2)

    def test_dashboard_discovery_never_invokes_inspection_or_changes_project(self):
        before = self.db.read_bytes()
        inventory = dict(machine="polaris", owner="a", checked_at="2026-01-02T00:00:00Z",
                         complete=True, jobs=[self.job])
        with patch.object(folder_actions, "_remote", return_value=inventory) as site:
            with patch("sys.stdin", StringIO('{"machine":"polaris"}')):
                result = status_sync.run(SimpleNamespace(config_dir=self.config, action="folder-discover",
                                                         source="polaris"))
            self.assertEqual(len(result["jobs"]), 1)
            self.assertEqual(len(result["folders"]), 1)
            site.assert_called_once()
            self.assertEqual(site.call_args.args[:2], ("polaris", "status_sync_history.py"))
            self.assertIn("collect_history('polaris', 'pbs'", site.call_args.args[2])
        self.assertEqual(before, self.db.read_bytes())

    def test_mixed_site_inspection_preserves_order_and_binds_tokens_to_site_and_account(self):
        path = "/scratch/study"
        self.save(dict(self.job, path=path))
        self.save(dict(self.job, owner="b", path=path), owner="b", machine="aurora")
        slurm = dict(self.job, job_id="7_3", path=path, owner="c", state="RUNNING", job_name="solver",
                     source="slurm_workdir", cluster="perlmutter", sluid="abc")
        self.save(slurm, dict(slurm, path=path+"2", job_id="8", sluid="def"), owner="c", machine="perlmutter")
        items = {(f["machine"], f["path"]): f["id"] for f in list_folders(self.config)["folders"]}
        order = [("perlmutter", path), ("aurora", path), ("perlmutter", path+"2"), ("polaris", path)]
        ids = [items[key] for key in order]
        calls = []

        def read(machine, owner, paths):
            calls.append((machine, owner, paths))
            return [dict(root=p, project_uid="study", issues=[], targets=[
                dict(uid=machine + p[-1], name="Single", kind="simulation", path=p,
                     job_id=("7_3" if p == path else "8") if machine == "perlmutter" else "7.server")
            ]) for p in paths]

        before = self.db.read_bytes()
        previews = inspect_folders(self.config, ids, read)["previews"]
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(calls, [("perlmutter", "c", [path, path+"2"]), ("aurora", "b", [path]),
                                 ("polaris", "a", [path])])
        self.assertEqual([p["id"] for p in previews], ids)
        self.assertEqual([p["owner"] for p in previews], ["c", "b", "c", "a"])
        self.assertTrue(all(len(p["links"]) == 1 for p in previews), previews)
        with self.assertRaises(ValueError):
            apply_folder(self.config, ids[0], previews[1]["token"], "study")
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(apply_folder(self.config, ids[0], previews[0]["token"], "study")["recorded"], 2)
        self.assertEqual(apply_folder(self.config, ids[1], previews[1]["token"], "study")["recorded"], 2)
        with ReadOnlyRepository(self.db) as repo:
            for machine, owner, scheduler in (("perlmutter", "c", "slurm"), ("aurora", "b", "pbs")):
                row = repo.get_entity(machine + "y")
                info = json.loads(row["metadata_json"])
                self.assertEqual((info["machine"], info["owner"], info["scheduler"]["type"]), (machine, owner, scheduler))
                self.assertEqual(info["target_machine"], machine)
                self.assertEqual(row["status"], "unknown")
                raw, = repo.conn.execute("SELECT metadata_json FROM event WHERE entity_id=?", (row["id"],)).fetchone()
                event = json.loads(raw)
                self.assertEqual((event["machine"], event["owner"], event["scheduler"]), (machine, owner, scheduler))
                if machine == "perlmutter":
                    self.assertEqual((event["cluster"], event["sluid"]), ("perlmutter", "abc"))
        self.save(dict(slurm, owner="d", path=path+"2"), owner="d", machine="perlmutter", day=3)
        with self.assertRaises(ValueError):
            apply_folder(self.config, ids[2], previews[2]["token"], "study")

    def test_reused_slurm_number_on_another_path_blocks_job_link(self):
        first = dict(self.job, job_id="42", state="RUNNING", job_name="solver", source="slurm_workdir",
                     path="/pscratch/case", cluster="perlmutter", sluid="a1")
        self.save(first, dict(first, path="/pscratch/later", submitted_at="2026-01-01T02:00:00Z",
                              started_at="2026-01-01T02:01:00Z", sluid="a2"), machine="perlmutter")
        item = next(f for f in list_folders(self.config)["folders"] if f["path"] == first["path"])
        packet = dict(root=item["path"], issues=[], targets=[
            dict(uid="single", name="Single", kind="simulation", path=item["path"], job_id="42")])
        preview, = inspect_folders(self.config, [item["id"]], lambda *_: [packet])["previews"]
        self.assertNotIn("token", preview)
        self.assertIn("reused", preview["issues"][0])

    def test_dashboard_routes_each_selected_site_and_keeps_other_account_failure_local(self):
        for machine, owner in (("aurora", "a"), ("perlmutter", "b")):
            root = self.config / machine
            root.mkdir()
            (root / "datamak_lite.json").write_text(json.dumps({"root_uid": machine, "entities": [
                dict(uid=machine, type="simulation", name="Example", path=str(root), metadata={"machine": machine})]}))
            job = dict(self.job, owner=owner, path=str(root), job_name="solver")
            if machine == "perlmutter":
                job.update(job_id="7", state="RUNNING", source="slurm_workdir", cluster=machine)
            self.save(job, owner=owner, machine=machine)
        ids = [f["id"] for f in list_folders(self.config)["folders"]]
        self.assertEqual(len(ids), 2)
        hosts = []

        def login(argv, **kw):
            hosts.append(argv[-2])
            output = StringIO()
            with redirect_stdout(output):
                exec(kw["input"], {"__package__": None})
            return SimpleNamespace(returncode=0, stdout=output.getvalue())

        before = self.db.read_bytes()
        with patch.object(folder_actions, "connection_options", return_value=()), \
                patch("subprocess.run", side_effect=login), \
                patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name="a")):
            result = folder_actions.run_folder_action("folder-inspect", self.config, {"ids": ids})
        self.assertCountEqual(hosts, ["aurora.alcf.anl.gov", "perlmutter.nersc.gov"])
        previews = {item["machine"]: item for item in result["previews"]}
        self.assertIn("token", previews["aurora"])
        self.assertNotIn("token", previews["perlmutter"])
        self.assertTrue(previews["perlmutter"]["issues"])
        self.assertEqual(self.db.read_bytes(), before)

    def test_packet_requires_matching_site_scheduler_and_exact_job_element(self):
        root = self.config / "selected"
        root.mkdir()
        packet = root / "datamak_lite.json"

        def read(site, **metadata):
            packet.write_text(json.dumps(dict(root_uid="run", entities=[
                dict(uid="run", type="simulation", path=str(root), metadata=metadata)])))
            return inspect_folder(str(root), site)

        with patch("os.scandir", side_effect=AssertionError("Unexpected folder search")):
            self.assertFalse(read("perlmutter", machine="WEST", target_machine="perlmutter.nersc.gov",
                                  slurm_job_id="55_0")["issues"])
            self.assertFalse(read("aurora", target_machine="aurora", pbs_job_id="55[2].pbs")["issues"])
            self.assertTrue(read("aurora", target_machine="polaris")["issues"])
            self.assertTrue(read("perlmutter", machine="aurora", target_machine="perlmutter")["issues"])
            self.assertTrue(read("perlmutter", target_machine="perlmutter", scheduler="pbs")["issues"])
            self.assertTrue(read("aurora", pbs_job_id="55[].pbs")["issues"])
            self.assertTrue(read("perlmutter", slurm_job_id="55.batch")["issues"])
            self.assertTrue(read("perlmutter", pbs_job_id="55")["issues"])
            self.assertTrue(read("perlmutter", target_run_directory="/other")["issues"])
            with self.assertRaises(ValueError):
                _path(Path("/grand/study"), "/lus/grand/projects/study", "aurora")
