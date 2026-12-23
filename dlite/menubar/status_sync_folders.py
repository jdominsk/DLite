"""Collect read-only Slurm observations for exact simulation directories."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import stat
import subprocess
from time import monotonic


LOG_TAIL_BYTES = 64 * 1024
JOB_ID = re.compile(r"[0-9]+(?:_[0-9]+)?")
CASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
WORKER_START = re.compile(r"\[([^\]]+)\] worker=\S+ starting case=(.+)")
WORKER_FINISH = re.compile(r"\[([^\]]+)\] finished status=(SUCCESS|CRASHED) exit_code=(-?\d+)")
STEP_ID = re.compile(r"[0-9]+(?:_[0-9]+)?\.[0-9]+")
STEP_RUNNING = re.compile(r"srun: StepId=(\S+) tasks? [0-9,\-]+: running")
INTERRUPTED_STEP_STATES = {"BOOT_FAIL", "CANCELLED", "DEADLINE", "NODE_FAIL", "PREEMPTED", "TIMEOUT"}
ACCOUNTING_MARGIN = timedelta(minutes=10)
LOG_MTIME_MARGIN = timedelta(seconds=5)
NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
AGIK_STEP = re.compile(r"completed step: \d+")
AGIK_TIME = re.compile(rf"final time: {NUMBER}")
AGIK_TOTAL = re.compile(rf"total \(completed work\): {NUMBER}")
AGIK_EVOLUTION = re.compile(rf"run with diagnostics and I/O: {NUMBER}")
SLURM_TIME_LIMIT = re.compile(
    r"(?:slurmstepd:|\[\d{4}-\d{2}-\d{2}T[\d:.]+\]) error: "
    r"\*\*\* STEP (?P<step>[\w.]+) ON \S+ CANCELLED AT \S+ DUE TO TIME LIMIT \*\*\*"
)
SLURM_TERMINATING_STEP = re.compile(r"srun: Terminating StepId=([\w.]+)")
SLURM_TIMEOUT_CLEANUP = re.compile(
    r"srun: (?:Job step aborted: Waiting up to \d+ seconds for job step to finish\."
    r"|error: \S+: tasks? [0-9,\-]+: Terminated)"
)
SLURM_FAILURE = re.compile(r"srun: error: \S+: tasks? [0-9,\-]+: Exited with exit code [1-9]\d*")


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return timestamp.replace(tzinfo=timezone.utc) if timestamp.tzinfo is None else timestamp.astimezone(timezone.utc)


def _stamp(value):
    return value.isoformat(timespec="seconds")


def _read_queue(directories, job_ids=None):
    """Read jobs once, then only retain exact work directories of interest."""
    if not directories or (job_ids is not None and not job_ids):
        return {}
    command = ["squeue", "--noheader", "--array", "--states=all", f"--user={os.getuid()}", "--format=%i|%T|%V|%S|%Z"]
    if job_ids is not None:
        command.append("--jobs=" + ",".join(sorted(job_ids)))
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8, check=False,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC", "SLURM_TIME_FORMAT": "standard"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode:
        return {}
    matches = defaultdict(list)
    for line in result.stdout.splitlines():
        fields = line.split("|", 4)
        if len(fields) != 5:
            continue
        job_id, state, submitted, started, work_dir = (field.strip() for field in fields)
        if not JOB_ID.fullmatch(job_id) or not work_dir.startswith("/"):
            continue
        directory = os.path.normpath(work_dir)
        if directory in directories and (job_ids is None or job_id in job_ids):
            matches[directory].append((job_id, state, submitted, started))
    return matches


def _read_tail(path):
    """Read only a fixed-size tail from a stable, regular text log."""
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as log:
            before = os.fstat(log.fileno())
            if not stat.S_ISREG(before.st_mode) or not before.st_size:
                return None
            start = max(0, before.st_size - LOG_TAIL_BYTES)
            log.seek(start)
            content = log.read(LOG_TAIL_BYTES)
            after = os.fstat(log.fileno())
            modified_at = datetime.fromtimestamp(after.st_mtime, timezone.utc)
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                return [], modified_at
    except OSError:
        return None
    if b"\0" in content:
        return None
    if not content.endswith(b"\n"):
        return [], modified_at
    lines = content.decode("utf-8", errors="replace").splitlines()
    return [line.strip() for line in lines[bool(start):] if line.strip()], modified_at


def _worker_attempt(lines, directory, case_id=None):
    for index in range(len(lines) - 1, -1, -1):
        start = WORKER_START.fullmatch(lines[index])
        if start is None:
            continue
        if index + 1 >= len(lines):
            return None
        location = lines[index + 1]
        matches_directory = location == f"run_dir={directory}" or (case_id is not None and location == "run_dir=.")
        if not matches_directory or (case_id is not None and start[2] != case_id):
            return None
        if started_at := _timestamp(start[1]):
            return started_at, lines[index + 2:]
        break
    return None


def _worker_status(attempt):
    """GX per-case worker logs record the directory and exit code per attempt."""
    if not attempt:
        return None
    started_at, lines = attempt
    if not lines or not (finish := WORKER_FINISH.fullmatch(lines[-1])):
        return None
    ended_at = _timestamp(finish[1])
    status, exit_code = finish[2], int(finish[3])
    if ended_at and started_at <= ended_at and ((status == "SUCCESS") == (exit_code == 0)):
        return status, ended_at
    return None


def _read_step_accounting(step_ids):
    if not step_ids:
        return {}
    try:
        result = subprocess.run(
            ["sacct", "--noheader", "--parsable2", "--jobs=" + ",".join(sorted(step_ids)),
             "--format=JobIDRaw,State,Start,End"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8, check=False,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC", "SLURM_TIME_FORMAT": "standard"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode:
        return {}
    matches = defaultdict(list)
    for line in result.stdout.splitlines():
        fields = line.split("|")
        if len(fields) != 4:
            continue
        step, state, started, ended = (field.strip() for field in fields)
        if step in step_ids and state:
            matches[step].append((state.split()[0].rstrip("+"), _timestamp(started), _timestamp(ended)))
    return matches


def _shared_log_tail(case, directory, expected_directory, suffix):
    relative = Path("pool_logs") / f"{case['case_id']}.{suffix}"
    evidence = str(Path(expected_directory) / relative)
    if evidence not in case.get("logs", []):
        return None
    path = Path(evidence)
    try:
        if path.resolve(strict=True) != directory / relative:
            return None
    except (OSError, RuntimeError):
        return None
    if tail := _read_tail(path):
        return tail[0], tail[1], evidence
    return None


def _shared_observation(case, directory, expected_directory):
    worker = _shared_log_tail(case, directory, expected_directory, "worker.log")
    if not worker or not (attempt := _worker_attempt(worker[0], expected_directory, case["case_id"])):
        return None, None
    if terminal := _worker_status(attempt):
        return {"status": terminal[0], "status_at": _stamp(terminal[1]), "evidence": worker[2]}, None
    started_at, after_start = attempt
    if any(not line.startswith(("run_script=", "nodes=")) for line in after_start):
        return None, None
    stderr = _shared_log_tail(case, directory, expected_directory, "stderr")
    if not stderr or stderr[1] < started_at:
        return None, None
    steps = {match[1] for line in stderr[0] if (match := STEP_RUNNING.fullmatch(line)) and STEP_ID.fullmatch(match[1])}
    if not steps:
        return None, None
    return None, (steps, started_at, stderr[1], stderr[2])


def _accounted_shared_stops(candidates):
    """Resolve Slurm step IDs from appended stderr against the latest worker claim."""
    accounting = _read_step_accounting({step for _, _, steps, _, _, _ in candidates for step in steps})
    attempts = []
    claims_per_step = Counter()
    for run_dir, case_id, steps, claimed_at, stderr_at, evidence in candidates:
        matches = [
            (step, state, started_at, ended_at)
            for step in steps for state, started_at, ended_at in accounting.get(step, ())
            if started_at is None or claimed_at <= started_at <= stderr_at
        ]
        claims_per_step.update({match[0] for match in matches})
        if len(matches) == 1:
            attempts.append((run_dir, case_id, evidence, matches[0]))

    observations = []
    for run_dir, case_id, evidence, (step, state, started_at, ended_at) in attempts:
        if (claims_per_step[step] != 1 or state not in INTERRUPTED_STEP_STATES
                or not started_at or not ended_at or started_at > ended_at):
            continue
        observations.append({
            "run_dir": run_dir, "case_id": case_id, "status": "INTERRUPTED", "status_at": _stamp(ended_at),
            "started_at": _stamp(started_at), "observed_at": _stamp(datetime.now(timezone.utc)),
            "job_id": step, "job_state": state, "evidence": evidence,
        })
    return observations


def _slurm_timed_out(lines):
    """Accept a terminal time-limit marker followed only by srun cleanup."""
    ending_steps = set()
    for line in reversed(lines):
        if match := SLURM_TIME_LIMIT.fullmatch(line):
            return not ending_steps or ending_steps == {match['step']}
        if match := SLURM_TERMINATING_STEP.fullmatch(line):
            ending_steps.add(match[1])
        elif not SLURM_TIMEOUT_CLEANUP.fullmatch(line):
            break
    return False


def _run_log_status(lines, modified_at, kind):
    # AGIK --run closes diagnostics/checkpoints before printing this footer.
    # GX's ordinary runtime footer can follow an early stop, so it does not
    # establish SUCCESS. For GX, the worker's recorded exit code is stronger.
    if (
        len(lines) >= 10 and AGIK_STEP.fullmatch(lines[-10]) and AGIK_TIME.fullmatch(lines[-9])
        and lines[-8] == "Coarse timings [wall seconds; phase times measured on host]:"
        and AGIK_EVOLUTION.fullmatch(lines[-2]) and AGIK_TOTAL.fullmatch(lines[-1])
    ):
        return "SUCCESS", modified_at
    if _slurm_timed_out(lines):
        return "INTERRUPTED", modified_at
    if kind == "agik" and (
        lines[-1].startswith("AGIK: ")
        or (len(lines) >= 2 and lines[-2].startswith("AGIK: ") and SLURM_FAILURE.fullmatch(lines[-1]))
    ):
        return "CRASHED", modified_at
    return None


def _log_observation(case, directory, expected_directory):
    kind = (case.get("kind") or "").strip().lower()
    evidence = []
    latest_unclassified = None
    for raw in case.get("logs", []):
        path = Path(raw)
        if not path.is_absolute() or path.suffix.lower() not in {".log", ".err", ".out"}:
            continue
        try:
            path = path.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        worker_log = path.name.endswith(".worker.log")
        if not worker_log and not path.is_relative_to(directory):
            continue
        tail = _read_tail(path)
        if not tail:
            continue
        lines, modified_at = tail
        reading = None
        if lines:
            reading = (_worker_status(_worker_attempt(lines, expected_directory)) if worker_log
                       else _run_log_status(lines, modified_at, kind))
        if reading:
            status, status_at = reading
            evidence.append((status_at, status, raw, modified_at))
        elif latest_unclassified is None or modified_at > latest_unclassified:
            latest_unclassified = modified_at
    if not evidence:
        return None
    latest_at, latest_status, latest_log, latest_modified = max(evidence)
    if any(status != latest_status and timestamp == latest_at for timestamp, status, _, _ in evidence):
        return None
    # A log modified later can belong to a new attempt with no terminal marker yet.
    if latest_unclassified is not None and latest_unclassified > latest_modified:
        return None
    return {"status": latest_status, "status_at": _stamp(latest_at), "evidence": latest_log}


def _registered_log_file(value, directory, run_dir):
    if not isinstance(value, str) or not value.startswith(run_dir + "/"):
        return None
    path = Path(value)
    try:
        relative = path.relative_to(run_dir)
        if ".." in relative.parts or path.resolve(strict=True) != directory / relative:
            return None
        info = path.lstat()
    except (OSError, RuntimeError, ValueError):
        return None
    if stat.S_ISREG(info.st_mode):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    return None


def _log_accounting_candidate(case, directory, run_dir):
    """Select an exact pair of registered logs and the recorded worker start."""
    claimed_at = _timestamp(case.get("started_at"))
    stdout, stderr = case.get("stdout_log"), case.get("stderr_log")
    logs = case.get("logs", ())
    if not claimed_at or stdout == stderr or stdout not in logs or stderr not in logs:
        return None
    stdout_file = _registered_log_file(stdout, directory, run_dir)
    stderr_file = _registered_log_file(stderr, directory, run_dir)
    if not stdout_file or not stdout_file[2] or not stderr_file:
        return None
    stdout_at = datetime.fromtimestamp(stdout_file[3] / 1e9, timezone.utc)
    if not claimed_at <= stdout_at <= claimed_at + timedelta(days=2):
        return None
    return run_dir, directory, claimed_at, stdout_at, stdout, stderr, stdout_file, stderr_file


def _read_log_accounting(start, end, path_pairs, timeout, job_ids=None):
    """Query only the invoking user's accounting in the bounded attempt window."""
    command = ["sacct", "--noheader", "--parsable2", f"--user={os.getuid()}",
               f"--starttime={start.strftime('%Y-%m-%dT%H:%M:%S')}",
               f"--endtime={end.strftime('%Y-%m-%dT%H:%M:%S')}",
               "--format=JobIDRaw,State,Start,End,StdOut%4096,StdErr%4096"]
    if job_ids is not None:
        if not job_ids:
            return {}
        command.append("--jobs=" + ",".join(sorted(job_ids)))
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC", "SLURM_TIME_FORMAT": "standard"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode:
        return {}
    matches = defaultdict(list)
    for line in result.stdout.splitlines():
        fields = line.split("|")
        if len(fields) != 6:
            continue
        step, state, started, ended, stdout, stderr = (field.strip() for field in fields)
        if STEP_ID.fullmatch(step) and (stdout, stderr) in path_pairs:
            state = state.split()[0].rstrip("+") if state else None
            matches[stdout, stderr].append((step, state, _timestamp(started), _timestamp(ended)))
    return matches


def _accounted_log_stops(candidates, scoped_jobs=None):
    # Cases launched together share one query. Keep a fixed budget for older,
    # separate attempts so they do not stall checks for the entire project.
    windows = defaultdict(list)
    for item in candidates:
        if scoped_jobs is not None and item[0] not in scoped_jobs:
            continue
        claim = item[2]
        window = claim.replace(minute=claim.minute // 15 * 15, second=0, microsecond=0)
        windows[window].append(item)
    observations = []
    deadline = monotonic() + 8
    for window in sorted(windows, reverse=True)[:3]:
        timeout = deadline - monotonic()
        if timeout <= 0:
            break
        group = windows[window]
        start = min(item[2] for item in group) - ACCOUNTING_MARGIN
        end = max(item[3] for item in group) + ACCOUNTING_MARGIN
        job_ids = {scoped_jobs[item[0]] for item in group} if scoped_jobs is not None else None
        accounting = _read_log_accounting(start, end, {(item[4], item[5]) for item in group}, timeout, job_ids)
        for run_dir, directory, claim, stdout_at, stdout, stderr, stdout_file, stderr_file in group:
            records = [item for item in accounting.get((stdout, stderr), []) if not item[2] or item[2] >= claim]
            if len(records) != 1:
                continue
            step, state, started_at, ended_at = records[0]
            if scoped_jobs is not None and scoped_jobs[run_dir] not in {step, step.partition(".")[0]}:
                continue
            if (state not in INTERRUPTED_STEP_STATES or not started_at or not ended_at
                    or not claim <= started_at <= claim + ACCOUNTING_MARGIN
                    or not started_at <= stdout_at <= ended_at + LOG_MTIME_MARGIN
                    or not started_at <= ended_at):
                continue
            stderr_at = datetime.fromtimestamp(stderr_file[3] / 1e9, timezone.utc)
            if stderr_at > ended_at + LOG_MTIME_MARGIN:
                continue
            if (_registered_log_file(stdout, directory, run_dir) != stdout_file
                    or _registered_log_file(stderr, directory, run_dir) != stderr_file):
                continue
            observations.append({
                "run_dir": run_dir, "status": "INTERRUPTED", "status_at": _stamp(ended_at),
                "started_at": _stamp(started_at), "observed_at": _stamp(datetime.now(timezone.utc)),
                "job_id": step, "job_state": state, "evidence": stdout, "stderr_log": stderr,
                "evidence_kind": "slurm_log_paths",
            })
    ids = Counter(item["job_id"] for item in observations)
    return [item for item in observations if ids[item["job_id"]] == 1]


def collect_folder_status(cases, scoped=False, *, recover=False):
    """Normal refresh matches registered Slurm IDs without opening any folders."""
    eligible = []
    for case in cases:
        run_dir = case.get("run_dir")
        if not isinstance(run_dir, str) or not run_dir.startswith("/"):
            continue
        case_id = case.get("case_id")
        if case_id is not None and (not isinstance(case_id, str) or not CASE_ID.fullmatch(case_id)):
            continue
        if not recover:
            if case_id is None:
                eligible.append((case, run_dir, os.path.normpath(run_dir)))
            continue
        try:
            resolved = Path(run_dir).resolve(strict=True)
            if resolved.is_dir():
                eligible.append((case, run_dir, resolved))
        except (OSError, RuntimeError):
            continue
    aliases = defaultdict(set)
    identities = Counter()
    for case, run_dir, directory in eligible:
        aliases[directory].add(run_dir)
        identities[directory, case.get("case_id")] += 1
    directories = {run_dir for case, run_dir, directory in eligible if case.get("case_id") is None
                   and len(aliases[directory]) == 1 and identities[directory, None] == 1}
    scoped_jobs = None
    job_ids = None
    if scoped or not recover:
        # An empty selection of scheduler IDs still permits exact registered logs.
        scoped_jobs = {}
        for case, run_dir, _ in eligible:
            job_id = str(case.get("job_id"))
            if run_dir in directories and (JOB_ID.fullmatch(job_id) or STEP_ID.fullmatch(job_id)):
                scoped_jobs[run_dir] = job_id
        job_ids = {job_id for job_id in scoped_jobs.values() if JOB_ID.fullmatch(job_id)}
    queue = _read_queue(directories, job_ids)
    observations, steps_to_check = [], []
    log_steps_to_check = []
    for case, run_dir, directory in eligible:
        case_id = case.get("case_id")
        if len(aliases[directory]) != 1 or identities[directory, case_id] != 1:
            continue
        jobs = queue.get(run_dir, [])
        if case_id is not None:
            reading, step = _shared_observation(case, directory, run_dir)
            if step is not None:
                steps_to_check.append((run_dir, case_id, *step))
        elif jobs:
            if len(jobs) != 1:
                continue
            job_id, state, submitted, started = jobs[0]
            recorded_job = case.get("job_id")
            if state not in {"PENDING", "RUNNING"} or str(recorded_job) != job_id:
                continue
            event_time = _timestamp(started if state == "RUNNING" else submitted)
            reading = {
                "status": state, "status_at": _stamp(event_time) if event_time else None,
                "job_id": job_id, "job_state": state, "evidence": "Slurm working directory",
            }
        elif recover:
            reading = _log_observation(case, directory, run_dir)
            claimed_at = _timestamp(case.get("started_at"))
            if reading and claimed_at and _timestamp(reading["status_at"]) < claimed_at:
                reading = None
            if not reading and (log_candidate := _log_accounting_candidate(case, directory, run_dir)):
                log_steps_to_check.append(log_candidate)
        else:
            continue
        if reading:
            observed_at = _stamp(datetime.now(timezone.utc))
            observation = {"run_dir": run_dir, "observed_at": observed_at, **reading}
            if case_id is not None:
                observation["case_id"] = case_id
            observations.append(observation)
    observations.extend(_accounted_shared_stops(steps_to_check))
    observations.extend(_accounted_log_stops(log_steps_to_check, scoped_jobs))
    return {"observations": observations, "checked": len(cases), "skipped": len(cases) - len(observations)}
