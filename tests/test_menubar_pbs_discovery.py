import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dlite.menubar import status_sync_polaris as pbs


def target(uid="case", root="/scan/run", kind="simulation", **details):
    return {"target_uid": uid, "root": root, "target_kind": kind, **details}


def job(root="/scan/run", state="R", **details):
    return {
        "Job_Owner": "owner@login", "Variable_List": {"PBS_O_WORKDIR": root, "SECRET": "private"},
        "job_state": state, "qtime": 1767358800, **details,
    }


def reply(stdout, code=0):
    return SimpleNamespace(stdout=stdout.encode("utf-8"), returncode=code)


class PBSDiscoveryTests(unittest.TestCase):
    def test_one_owner_lookup_for_pool_and_standalone_including_history(self):
        jobs = {
            "1.site": job("/scan/pool", stime=1767358860),
            "2.site": job("/scan/./run/", "F", Exit_status=-29, history_timestamp=1767359900),
            "3.site": job(Job_Owner="owner2@login"),
            "4.site": job("/scan/run/other"),
            "5.site": job("/scan/running"),
            "6.site": job(Variable_List={"PBS_O_WORKDIR": "/scan"}, Job_Name="case"),
            "7.site": job(),  # Not in the owner's qselect response.
        }
        with patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name="owner")), patch.object(
            pbs.subprocess, "run", side_effect=[
                reply("1.site\n2.site\n3.site\n4.site\n5.site\n6.site\n"),
                reply(json.dumps({"Jobs": jobs})),
            ],
        ) as run:
            rows = pbs.discover_pbs_jobs([target("pool", "/scan/pool", "pool"), target()])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0], ["qselect", "-x", "-u", "owner"])
        self.assertEqual(run.call_args_list[1].args[0],
                         ["qstat", "-f", "-F", "json", "-E", "-x", *list(jobs)[:6]])
        self.assertEqual(set(rows), {"pool", "case"})
        self.assertEqual((rows["pool"]["job_id"], rows["pool"]["status"]), ("1.site", "RUNNING"))
        self.assertEqual(rows["case"]["job_id"], "2.site")
        self.assertEqual(rows["case"]["run_dir"], "/scan/run")
        self.assertEqual(rows["case"]["status"], "INTERRUPTED")
        self.assertEqual(rows["case"]["evidence_kind"], "pbs_workdir")
        self.assertEqual(rows["case"]["submitted_at"], "2026-01-02T13:00:00Z")
        self.assertNotIn("private", json.dumps(rows))

    def test_paired_default_streams_resolve_alias_without_environment(self):
        with TemporaryDirectory() as temp:
            root, link = Path(temp) / "project", Path(temp) / "alias"
            root.mkdir()
            link.symlink_to(root)
            entry = job(Submit_Host="login", Job_Name="scan", Output_Path=f"login:{root}/scan.o42",
                        Error_Path=f"login:{root}/scan.e42")
            del entry["Variable_List"]
            with patch.object(pbs, "_owner_jobs", return_value={"42.site": entry}):
                row = pbs.discover_pbs_jobs([target(root=str(link))])["case"]
            self.assertEqual(row["run_dir"], str(link))
            self.assertEqual(row["evidence_kind"], "pbs_output_paths")
            self.assertEqual(row["job_id"], "42.site")

    def test_paired_streams_require_consistent_host_name_number_and_directory(self):
        entry = job(Submit_Host="login", Job_Name="scan", Output_Path="login:/scan/run/scan.o42",
                    Error_Path="login:/scan/run/scan.e42")
        del entry["Variable_List"]
        for change in (
            {"Variable_List": {"PBS_O_WORKDIR": "/other"}}, {"Variable_List": {"PBS_O_WORKDIR": None}},
            {"Job_Owner": "owner@other"}, {"Submit_Host": "other"}, {"Job_Name": "unrelated"},
            {"Output_Path": "other:/scan/run/scan.o42"}, {"Error_Path": "login:/other/scan.e42"},
            {"Output_Path": "login:/scan/run/scan.o24"}, {"Error_Path": "login:/scan/run/scan.o42"},
            {"Output_Path": None}, {"Error_Path": "login:/scan/run/scan.log"},
        ):
            with self.subTest(change=change), patch.object(pbs, "_owner_jobs", return_value={
                "42.site": {**entry, **change},
            }):
                self.assertEqual(pbs.discover_pbs_jobs([target()]), {})

    def test_multiple_retained_finishes_need_exact_worker_id_and_no_live_competitor(self):
        finished = job(state="F", Exit_status=0, obittime=1767358900)
        jobs = {"1.site": finished, "2.site": finished}
        pool = target(kind="pool", job_id="2.site")
        with patch.object(pbs, "_owner_jobs", return_value=jobs):
            self.assertEqual(pbs.discover_pbs_jobs([pool])["case"]["job_id"], "2.site")
            self.assertFalse(pbs.discover_pbs_jobs([target(kind="pool")]))
            self.assertFalse(pbs.discover_pbs_jobs([target(kind="pool", job_id="2.other")]))
            self.assertFalse(pbs.discover_pbs_jobs([target(job_id="2.site")]))
            jobs["3.site"] = job()
            self.assertFalse(pbs.discover_pbs_jobs([pool]))

    def test_requeue_uses_original_submission_and_unique_live_allocation(self):
        jobs = {"1.site": job(state="F", Exit_status=0, obittime=1767358900),
                "2.site": job(state="Q", ctime=1767359000, qtime=1767360000)}
        with patch.object(pbs, "_owner_jobs", return_value=jobs):
            row = pbs.discover_pbs_jobs([target()])["case"]
            self.assertEqual(row["submitted_at"], "2026-01-02T13:03:20Z")
            self.assertEqual(row["status_at"], "2026-01-02T13:20:00+00:00")
            self.assertEqual(row["status"], "PENDING")
            self.assertFalse(pbs.discover_pbs_jobs([target(updated_at="2026-01-02 13:10:00")]))
            self.assertFalse(pbs.discover_pbs_jobs([target(job_id="3.site")]))
            self.assertFalse(pbs.discover_pbs_jobs([target(), target("other", "/other", job_id="2.site")]))

    def test_no_matching_by_age_or_job_name(self):
        finished = job(state="F", obittime=1767358900, Exit_status=0)
        for jobs in (
            [job(), job(state="Q")], [job(), job(state="H")], [finished, finished],
            [job(state="F", Exit_status=0)], [job(stime=1767358799)],
            [job(qtime=None)], [job(qtime=9999999999)], [job(Variable_List={}, Job_Name="case")],
        ):
            with self.subTest(jobs=jobs), patch.object(
                pbs, "_owner_jobs", return_value={f"{i}.site": item for i, item in enumerate(jobs)}
            ):
                self.assertEqual(pbs.discover_pbs_jobs([target()]), {})

    def test_unusable_or_shared_roots_need_no_scheduler_query(self):
        with patch.object(pbs, "_owner_jobs") as read:
            self.assertEqual(pbs.discover_pbs_jobs([target(), target("other", "/scan/./run", "pool")]), {})
            self.assertEqual(pbs.discover_pbs_jobs([target(), target(root="/other")]), {})
            self.assertEqual(pbs.discover_pbs_jobs([target(root="/"), target(root="relative")]), {})
            read.assert_not_called()

    def test_no_unbounded_or_partial_selection_on_timeout_or_overflow(self):
        too_many = "\n".join(f"{i}.site" for i in range(pbs.PBS_DISCOVERY_LIMIT + 1))
        for result in (reply(too_many), reply("1.site", code=1), reply(""), reply("-u\nother\n"),
                       pbs.subprocess.TimeoutExpired("qselect", 3)):
            with self.subTest(result=result), patch.object(pbs.subprocess, "run", side_effect=[result]) as run:
                self.assertEqual(pbs.discover_pbs_jobs([target()]), {})
                run.assert_called_once()

    def test_partial_or_duplicate_history_cannot_prove_uniqueness(self):
        for extra in ("", ', "2.site": {}, "2.site": {}'):
            with self.subTest(extra=extra), patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name="owner")), \
                    patch.object(pbs.subprocess, "run", side_effect=[
                        reply("1.site\n2.site\n"), reply('{"Jobs":{"1.site":' + json.dumps(job()) + extra + '}}')
                    ]):
                self.assertFalse(pbs.discover_pbs_jobs([target()]))
