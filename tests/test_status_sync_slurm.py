"""Slurm allocation checks use mocked CLI output only."""

from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dlite.menubar import status_sync_slurm as slurm


SUBMIT = "2025-05-01T01:15:30"
START = "2025-05-01T01:25:40"
END = "2025-05-01T02:50:40"
ROOT = "/pscratch/a/scan A"


def active(job, state="RUNNING", user="alice", root=ROOT, start=START):
    return f"{job}|{state}|{SUBMIT}|{start}|{root}|{user}"


def finished(job, state="COMPLETED", code="0:0", user="alice", cluster="pm", root=ROOT, start=START, end=END):
    return f"{job}|{user}|{cluster}|{state}|{SUBMIT}|{start}|{end}|{code}|{root}"


def cached(job):
    return dict(job_id=job, status="SUCCESS", job_state="COMPLETED", run_dir=ROOT, submitted_at=SUBMIT + "Z",
                started_at=START + "Z", finished_at=END + "Z", status_at=END + "Z", observed_at=END + "Z", exit_code=0)


class SlurmReaderTests(unittest.TestCase):
    def setUp(self):
        self.queue, self.accounting, self.calls = [], [], []
        for change in (patch.object(slurm.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="alice")),
                       patch.object(slurm.subprocess, "run", side_effect=self.command)):
            change.start()
            self.addCleanup(change.stop)

    def command(self, command, **opts):
        self.assertIn("--local", command)
        self.assertIn("--user=alice", command)
        self.assertIn("--array", command)
        self.assertEqual(opts["env"]["TZ"], "UTC")
        self.assertGreater(opts["timeout"], 0)
        self.assertLessEqual(opts["timeout"], 8)
        ids = next(value.removeprefix("--jobs=") for value in command if value.startswith("--jobs="))
        self.calls.append((command[0], set(ids.split(","))))
        if command[0] == "squeue":
            self.assertIn("--format=%i|%T|%V|%S|%Z|%u", command)
            response = self.queue
        else:
            self.assertEqual(command[0], "sacct")
            self.assertIn("--allocations", command)
            self.assertIn("--duplicates", command)
            self.assertIn("--parsable2", command)
            self.assertIn("--format=JobID,User,Cluster,State,Submit,Start,End,ExitCode,WorkDir", command)
            response = self.accounting
        if isinstance(response, Exception):
            raise response
        if isinstance(response, subprocess.CompletedProcess):
            return response
        return subprocess.CompletedProcess(command, 0, stdout="\n".join(response), stderr="")

    def test_streamed_reader_uses_one_queue_and_only_accounts_for_missing_exact_ids(self):
        self.queue = [active("10"), active("11_0", "PENDING", start="2099-01-01T00:00:00"), active("11_1")]
        self.accounting = [finished("12.batch"), finished("12.0"), finished("12"), finished("13_4"), finished("13_3")]
        stream = {}
        exec(compile(Path(slurm.__file__).read_text(), "<slurm>", "exec"), stream)
        with (patch("os.path.realpath", side_effect=AssertionError("Directory probe")),
              patch("os.stat", side_effect=AssertionError("File probe"))):
            jobs = stream["collect_slurm"](["10", "10", "11_0", "12", "13_3", "14", "15.batch", "16,17"])
        self.assertEqual(self.calls, [("squeue", {"10", "11_0", "12", "13_3", "14"}),
                                      ("sacct", {"12", "13_3", "14"})])
        self.assertEqual(set(jobs), {"10", "11_0", "12", "13_3"})
        self.assertEqual(jobs["10"]["status"], "RUNNING")
        self.assertEqual(jobs["10"]["started_at"], START + "Z")
        self.assertEqual(jobs["11_0"]["status_at"], SUBMIT + "Z")
        self.assertNotIn("started_at", jobs["11_0"])
        self.assertEqual(jobs["12"], dict(cached("12"), started_at=START + "Z", finished_at=END + "Z",
                                          observed_at=jobs["12"]["observed_at"]))
        self.assertTrue(jobs["12"]["observed_at"].endswith("Z"))
        self.assertEqual(jobs["13_3"]["job_id"], "13_3")

    def test_expired_id_can_have_a_verified_terminal_record(self):
        self.queue = subprocess.CompletedProcess([], 1, stdout="", stderr="slurm_load_jobs error: Invalid job id specified")
        self.accounting = [finished("1")]
        self.assertEqual(slurm.collect_slurm(["1"])["1"]["status"], "SUCCESS")

    def test_terminal_status_uses_native_state_and_signal(self):
        self.accounting = [finished("1", "TIMEOUT", "0:9"), finished("2", "FAILED", "5:0"),
                           finished("3", "CANCELLED by 1023"), finished("4", "OUT_OF_MEMORY", "0:9")]
        jobs = slurm.collect_slurm(["1", "2", "3", "4"])
        self.assertEqual({k: (v["status"], v["exit_code"]) for k, v in jobs.items()},
                         {"1": ("INTERRUPTED", 137), "2": ("CRASHED", 5),
                          "3": ("INTERRUPTED", 0), "4": ("CRASHED", 137)})
        self.assertEqual(jobs["3"]["job_state"], "CANCELLED")

    def test_unknown_or_conflicting_queue_evidence_blocks_terminal_reuse(self):
        self.queue = [active("1", user="bob"), active("2"), active("2"), active("3", "COMPLETING"),
                      active("4", root="relative"), active("5", start="Unknown"), active("6", "PENDING"),
                      active("8_2")]
        ids = list("12345678")
        jobs = slurm.collect_slurm(ids, terminal={job: cached(job) for job in ids})
        self.assertEqual(self.calls, [("squeue", set(ids))])
        self.assertEqual(set(jobs), {"6", "7"})
        self.assertEqual(jobs["6"]["status"], "PENDING")
        self.assertEqual(jobs["7"]["observed_at"], END + "Z")

    def test_steps_requeues_other_owners_and_contradictory_times_are_inconclusive(self):
        self.accounting = [
            finished("1.batch"), finished("1.extern"), finished("2", user="bob"), finished("3", start="Unknown"),
            finished("4", state="REQUEUED"), finished("4"), finished("5"), finished("5", cluster="other"),
            finished("6", code="0:9"), finished("7", root="/a/../x"), finished("8", end=SUBMIT),
            finished("9", state="RUNNING"), finished("10", "FAILED", "0:0"), finished("11", code="0"),
        ]
        self.assertFalse(slurm.collect_slurm([str(n) for n in range(1, 12)]))

    def test_cache_never_survives_a_queue_failure_or_conflicting_identity(self):
        for response in [subprocess.TimeoutExpired("squeue", 8), OSError("offline"), ["malformed queue"],
                         subprocess.CompletedProcess([], 1, stdout="", stderr="controller down")]:
            self.queue = response
            self.assertEqual(slurm.collect_slurm(["1"], terminal={"1": cached("1")}), {})
        self.assertEqual([cmd for cmd, _ in self.calls], ["squeue"] * 4)
        self.queue = [active("1")]
        self.accounting = subprocess.TimeoutExpired("sacct", 8)
        jobs = slurm.collect_slurm(["1", "2", "3", "4", "5"], terminal={
            "2": cached("42"), "3": dict(cached("3"), owner="bob"), "4": dict(cached("4"), status="RUNNING"),
            "5": dict(cached("5"), observed_at=SUBMIT + "Z"),
        })
        self.assertEqual(set(jobs), {"1"})
        self.assertEqual(self.calls[-1], ("sacct", {"2", "3", "4", "5"}))

    def test_invalid_ids_are_never_queried_and_accounting_batches_do_not_overlap(self):
        self.assertEqual(slurm.collect_slurm(["", 19, "7.1", "8.*", "9_[1-8]", "10+2", "--all"]), {})
        self.assertEqual(self.calls, [])
        ids = {str(n + 1) for n in range(slurm._SLURM_BATCH + 1)}
        slurm.collect_slurm(ids)
        self.assertEqual([cmd for cmd, _ in self.calls], ["squeue", "sacct", "sacct"])
        self.assertEqual(self.calls[0][1], ids)
        self.assertTrue(self.calls[1][1].isdisjoint(self.calls[2][1]))
        self.assertEqual(self.calls[1][1] | self.calls[2][1], ids)
