"""Read known Slurm allocations on the login host (streamed, Python 3.9+)."""

from collections import defaultdict
from datetime import datetime, timezone
import os
import pwd
import re
import subprocess
from time import monotonic


_SLURM_ALLOCATION = re.compile(r"[1-9][0-9]{0,9}(?:_[0-9]{1,10})?")
_SLURM_INTERRUPTED = {"CANCELLED", "TIMEOUT", "PREEMPTED", "BOOT_FAIL", "NODE_FAIL", "DEADLINE"}
_SLURM_BATCH = 256


def _slurm_time(value):
    # Slurm prints zone-free times in the command's TZ. Stored evidence includes its zone.
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        stamp = stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError):
        return None


def _slurm_directory(value):
    if isinstance(value, str) and value.startswith("/") and "\0" not in value and ".." not in value.split("/"):
        path = os.path.normpath(value)
        if path.strip("/"):
            return path
    return None


def _slurm_terminal_status(state, code):
    if type(code) is not int or not 0 <= code <= 255:
        return None
    if state == "COMPLETED" and code == 0:
        return "SUCCESS"
    if state in _SLURM_INTERRUPTED:
        return "INTERRUPTED"
    if state == "OUT_OF_MEMORY" or (state == "FAILED" and code):
        return "CRASHED"
    return None


def _slurm_cached(job_id, record, owner, now):
    """Reuse only a verified terminal allocation from this account's site ledger."""
    if (not isinstance(record, dict) or record.get("job_id") != job_id or record.get("owner", owner) != owner
            or not isinstance(record.get("job_state"), str)):
        return None
    status = _slurm_terminal_status(record["job_state"], record.get("exit_code"))
    directory = _slurm_directory(record.get("run_dir"))
    submitted, started, ended, observed = (_slurm_time(record.get(key)) for key in
                                           ("submitted_at", "started_at", "status_at", "observed_at"))
    if (not status or record.get("status") != status or not directory
            or not submitted or not started or not ended or not observed
            or not submitted <= started <= ended <= observed <= now
            or _slurm_time(record.get("finished_at")) != ended):
        return None
    return dict(job_id=job_id, job_state=record["job_state"], status=status, exit_code=record["exit_code"],
                run_dir=directory, submitted_at=submitted, started_at=started, status_at=ended,
                finished_at=ended, observed_at=observed)


def _slurm_environment():
    # Inherited client filters or a cluster override could hide an active requeue.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SQUEUE_", "SACCT_")) and k != "SLURM_CLUSTERS"}
    env.update(LC_ALL="C", TZ="UTC", SLURM_TIME_FORMAT="standard")
    return env


def _slurm_query(tool, owner, ids, timeout):
    command = [tool, "--local", "--noheader", "--array", f"--user={owner}", "--jobs=" + ",".join(sorted(ids))]
    if tool == "squeue":
        command += ["--states=all", "--format=%i|%T|%V|%S|%Z|%u"]
    else:
        command += ["--allocations", "--duplicates", "--parsable2",
                    "--format=JobID,User,Cluster,State,Submit,Start,End,ExitCode,WorkDir"]
    env = _slurm_environment()
    try:
        reply = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=timeout, check=False, env=env)
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return None
    if reply.returncode:
        # An expired exact ID can produce a diagnostic instead of an empty queue.
        if (tool == "squeue" and len(ids) == 1 and not reply.stdout.strip()
                and re.fullmatch(r"(?:squeue: error: )?(?:slurm_load_jobs error: )?Invalid job id specified",
                                 (getattr(reply, "stderr", "") or "").strip())):
            return {}
        return None
    rows = defaultdict(list)
    for line in reply.stdout.splitlines():
        if not line.strip():
            continue
        fields = line.split("|")
        job = fields[0]
        if tool == "squeue" and not _SLURM_ALLOCATION.fullmatch(job):
            return None  # Malformed output is not an empty queue.
        if job in ids:
            rows[job].append(fields)
        parent, _, index = job.partition("_")
        if index and parent in ids:
            # An array element cannot stand for its parent or permit an old parent result.
            rows[parent].append(None)
    # A duplicate can be a requeue, a resized allocation or a recycled job number.
    return {job: group[0] if len(group) == 1 else None for job, group in rows.items()}


def _slurm_queue_job(row, owner, observed):
    if not row or len(row) != 6:
        return None
    job, state, submit, start, workdir, user = row
    submitted = _slurm_time(submit)
    directory = _slurm_directory(workdir)
    if (user != owner or state not in {"RUNNING", "PENDING"} or not directory
            or not submitted or submitted > observed):
        return None
    result = dict(job_id=job, status=state, job_state=state, run_dir=directory, submitted_at=submitted,
                  status_at=submitted, observed_at=observed, exit_code=None)
    if state == "RUNNING":
        started = _slurm_time(start)
        if not started or not submitted <= started <= observed:
            return None
        result.update(status_at=started, started_at=started)
    return result


def _slurm_accounted_job(row, owner, observed):
    if not row or len(row) != 9:
        return None
    job, user, cluster, state, submit, start, end, exit_status, workdir = row
    if re.fullmatch(r"CANCELLED by [0-9]+", state):
        state = "CANCELLED"
    directory = _slurm_directory(workdir)
    submitted, started, ended = map(_slurm_time, (submit, start, end))
    if (user != owner or not cluster or not directory or not submitted or not started or not ended
            or not submitted <= started <= ended <= observed
            or not re.fullmatch(r"[0-9]{1,3}:[0-9]{1,3}", exit_status)):
        return None
    code, signal = map(int, exit_status.split(":"))
    if signal:
        code = code or (128 + signal)
    status = _slurm_terminal_status(state, code)
    if not status:
        return None
    return dict(job_id=job, job_state=state, status=status, run_dir=directory, submitted_at=submitted,
                started_at=started, finished_at=ended, status_at=ended, observed_at=observed, exit_code=code)


def collect_slurm(job_ids, *, terminal=None, accounting=None):
    """Collect allocation evidence only. The caller binds it to an exact directory and submission.

    A terminal allocation never establishes a pool worker's outcome. A failed queue check
    cannot authorize reuse of a previous terminal result.
    """
    ids = {job for job in job_ids if isinstance(job, str) and _SLURM_ALLOCATION.fullmatch(job)}
    if not ids:
        return {}
    try:
        owner = pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):
        return {}
    if not owner:
        return {}
    queue = _slurm_query("squeue", owner, ids, 8)
    if queue is None:
        return {}
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    results = {}
    for job, row in queue.items():
        if active := _slurm_queue_job(row, owner, now):
            results[job] = active
    # Even an unrecognized or conflicting queue row blocks older accounting for that ID.
    missing = []
    unresolved = ids - queue.keys()
    if accounting is not None:
        unresolved.intersection_update(accounting)
    for job in sorted(unresolved):
        cached = _slurm_cached(job, (terminal or {}).get(job), owner, now)
        if cached:
            results[job] = cached
        else:
            missing.append(job)
    deadline = monotonic() + 8
    for offset in range(0, len(missing), _SLURM_BATCH):
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        batch = set(missing[offset:offset + _SLURM_BATCH])
        records = _slurm_query("sacct", owner, batch, remaining)
        if records is None:
            break
        observed = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for job, row in records.items():
            if finished := _slurm_accounted_job(row, owner, observed):
                results[job] = finished
    return results
