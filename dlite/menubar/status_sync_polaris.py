"""Read exact job records from PBS on the Polaris login host."""

from datetime import datetime, timezone
import json
import os
import re
import subprocess


PBS_JOB_ID = re.compile(r"[0-9]+\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*")
PBS_TERMINATED_SUBSTATE = 91
PBS_WALLTIME_EXIT = -29


def _integer(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]+", value):
        try:
            return int(value)
        except ValueError:
            pass
    return None


def _timestamp(value):
    try:
        epoch = _integer(value)
        if epoch is not None and epoch > 0:
            return datetime.fromtimestamp(epoch, timezone.utc)
        if isinstance(value, str):
            # qstat formats scheduler epoch timestamps in its own timezone.
            return datetime.strptime(value, "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _pbs_status(job):
    state = job.get("job_state")
    if state == "R":
        return "RUNNING", _timestamp(job.get("stime")), None
    if state in ("Q", "W"):
        return "PENDING", _timestamp(job.get("qtime")), None
    if state != "F":
        return None

    ended_at = _timestamp(job.get("obittime")) or _timestamp(job.get("history_timestamp"))
    started_at = _timestamp(job.get("stime"))
    if not ended_at or (started_at and ended_at < started_at):
        return None

    exit_code = _integer(job.get("Exit_status"))
    # The terminal substate identifies qdel. OpenPBS reserves its negative
    # walltime exit status for a scheduler-enforced walltime limit.
    if _integer(job.get("substate")) == PBS_TERMINATED_SUBSTATE or exit_code == PBS_WALLTIME_EXIT:
        return "INTERRUPTED", ended_at, exit_code
    if exit_code == 0:
        return "SUCCESS", ended_at, exit_code
    if exit_code is not None and 0 < exit_code < 128:
        return "CRASHED", ended_at, exit_code
    return None


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        fields[key] = None if key in fields else value
    return fields


def _query_jobs(job_ids):
    if not job_ids:
        return {}
    try:
        result = subprocess.run(
            ["qstat", "-f", "-F", "json", "-E", "-x", *job_ids],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=10, check=False, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
        # A query that includes an expired job may return a nonzero status
        # while still reporting other exact IDs successfully in its JSON.
        response = json.loads(result.stdout.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}
    jobs = response.get("Jobs") if isinstance(response, dict) else None
    return jobs if isinstance(jobs, dict) else {}


def collect_status(job_ids):
    """Return confirmed states for the full PBS IDs already recorded locally."""
    selected = sorted({job_id for job_id in job_ids
                       if isinstance(job_id, str) and PBS_JOB_ID.fullmatch(job_id)})
    jobs = _query_jobs(selected)
    observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    observations = []
    for job_id in selected:
        job = jobs.get(job_id)
        result = _pbs_status(job) if isinstance(job, dict) else None
        if result is None:
            continue
        status, status_at, exit_code = result
        observations.append({
            "job_id": job_id, "job_state": job["job_state"], "status": status,
            "status_at": status_at.isoformat(timespec="seconds") if status_at else None,
            "observed_at": observed_at, "exit_code": exit_code,
        })
    return {
        "observations": observations, "checked": len(job_ids), "skipped": len(job_ids) - len(observations),
    }
