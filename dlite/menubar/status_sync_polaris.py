"""Read exact PBS records and discover jobs for registered login-host directories."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import os
import re
import subprocess


PBS_JOB_ID = re.compile(r"[0-9]+\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*")
PBS_TERMINATED_SUBSTATE = 91
PBS_WALLTIME_EXIT = -29
PBS_DISCOVERY_LIMIT = 256


def _integer(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]+", value):
        try:
            return int(value)
        except ValueError:
            pass
    return None


def _pbs_timestamp(value):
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
        return "RUNNING", _pbs_timestamp(job.get("stime")), None
    if state in ("Q", "W"):
        return "PENDING", _pbs_timestamp(job.get("qtime")), None
    if state != "F":
        return None

    ended_at = _pbs_timestamp(job.get("obittime")) or _pbs_timestamp(job.get("history_timestamp"))
    started_at = _pbs_timestamp(job.get("stime"))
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


def _query_jobs(job_ids, history, *, timeout=22):
    if not job_ids:
        return {}
    try:
        result = subprocess.run(
            ["qstat", "-f", "-F", "json", "-E", *(["-x"] if history else []), *job_ids],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=False, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
        # A query that includes an expired job may return a nonzero status
        # while still reporting other exact IDs successfully in its JSON.
        response = json.loads(result.stdout.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}
    jobs = response.get("Jobs") if isinstance(response, dict) else None
    return jobs if isinstance(jobs, dict) else {}


def _pbs_directory(path):
    if isinstance(path, str) and path.startswith("/") and "\0" not in path:
        root = os.path.realpath(path)
        if root != "/":
            return root
    return None


def _pbs_job_directory(job_id, job):
    """Prefer PBS_O_WORKDIR. Some sites omit the environment from qstat."""
    variables = job.get("Variable_List", {})
    if not isinstance(variables, dict):
        return None, None
    if "PBS_O_WORKDIR" in variables:
        return _pbs_directory(variables["PBS_O_WORKDIR"]), "pbs_workdir"

    # Without a working directory, require both default PBS stream names
    # on the exact submission host and in the same canonical directory.
    host, name = job.get("Submit_Host"), job.get("Job_Name")
    if (not isinstance(host, str) or not host or host != job["Job_Owner"].partition("@")[2]
            or not isinstance(name, str) or not name or "/" in name):
        return None, None
    number = job_id.split(".", 1)[0]
    roots = set()
    for field, stream in (("Output_Path", "o"), ("Error_Path", "e")):
        path = job.get(field)
        if not isinstance(path, str) or not path.startswith(host + ":/"):
            return None, None
        directory, filename = os.path.split(path[len(host) + 1:])
        if filename != f"{name}.{stream}{number}":
            return None, None
        roots.add(_pbs_directory(directory))
    if len(roots) != 1:
        return None, None
    return roots.pop(), "pbs_output_paths"


def _owner_jobs():
    """OpenPBS disallows -u with JSON output. Select IDs, then query once."""
    import pwd

    try:
        owner = pwd.getpwuid(os.getuid()).pw_name
        selected = subprocess.run(
            ["qselect", "-x", "-u", owner], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=False,
        )
        ids = selected.stdout.decode("utf-8").split()
    except (KeyError, OSError, subprocess.TimeoutExpired, ValueError):
        return {}
    # Never truncate a set and turn an ambiguous directory into a unique match.
    if selected.returncode or not ids or len(ids) > PBS_DISCOVERY_LIMIT:
        return {}
    ids = [job_id for job_id in ids if PBS_JOB_ID.fullmatch(job_id)]
    jobs = _query_jobs(ids, history=True, timeout=5)
    # A partial reply can confirm an exact ID, but cannot establish uniqueness.
    if any(not isinstance(jobs.get(job_id), dict) for job_id in ids):
        return {}
    return {job_id: jobs[job_id] for job_id in ids
            if isinstance(jobs[job_id].get("Job_Owner"), str)
            and jobs[job_id]["Job_Owner"].partition("@")[0] == owner}


def _pbs_discovery_observation(target, job_id, job, now):
    result = _pbs_status(job)
    if not result or (target.get("job_id") and target["job_id"] != job_id):
        return None
    # qtime can advance on requeue. Keep the original creation time when available.
    submitted = _pbs_timestamp(job.get("ctime")) or _pbs_timestamp(job.get("qtime"))
    if not submitted or submitted > now:
        return None
    if target.get("updated_at"):
        try:
            updated = datetime.fromisoformat(target["updated_at"].replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError):
            return None
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        if submitted < updated:
            return None
    status, status_at, exit_code = result
    if status_at and not submitted <= status_at <= now:
        return None
    if status == "PENDING" and not status_at:
        status_at = submitted
    return {
        "job_id": job_id, "job_state": job["job_state"], "status": status,
        "status_at": status_at.isoformat(timespec="seconds") if status_at else None,
        "submitted_at": submitted.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "observed_at": now.isoformat(timespec="seconds"), "exit_code": exit_code,
        "run_dir": target["root"],
    }


def discover_pbs_jobs(targets):
    """Match by owner and exact directory. A pool match identifies only its allocation."""
    roots = defaultdict(list)
    registered = defaultdict(set)
    for target in targets:
        if target.get("job_id"):
            registered[target["job_id"]].add(target["target_uid"])
        root = _pbs_directory(target.get("root"))
        if root and target.get("target_uid") and target.get("target_kind") in ("pool", "simulation"):
            roots[root].append(target)
    counts = Counter(t["target_uid"] for group in roots.values() for t in group)
    unique = {root: group[0] for root, group in roots.items()
              if len(group) == 1 and counts[group[0]["target_uid"]] == 1}
    if not unique:
        return {}
    candidates = defaultdict(list)
    for job_id, job in _owner_jobs().items():
        root, kind = _pbs_job_directory(job_id, job)
        if root in unique:
            candidates[root].append((job_id, job, kind))
    matches = {}
    now = datetime.now(timezone.utc)
    for root, jobs in candidates.items():
        # Prefer a sole live job to previous attempts. Never choose by age
        # among competing jobs, including held jobs and incomplete history.
        target = unique[root]
        live = [item for item in jobs if item[1].get("job_state") != "F"]
        if live:
            jobs = live
        elif target["target_kind"] == "pool" and (target.get("finished_id") or target.get("job_id")):
            # A current worker's exact allocation ID can distinguish retained finishes.
            job_id = target.get("finished_id") or target["job_id"]
            jobs = [item for item in jobs if item[0] == job_id]
        if len(jobs) != 1:
            continue
        job_id, job, kind = jobs[0]
        if registered.get(job_id) and registered[job_id] != {target["target_uid"]}:
            continue
        row = _pbs_discovery_observation(target, job_id, job, now)
        if row:
            matches[target["target_uid"]] = {**row, "evidence_kind": kind}
    return matches


def collect_status(job_ids, history=True):
    """Return confirmed states for the full PBS IDs already recorded locally."""
    selected = sorted({job_id for job_id in job_ids
                       if isinstance(job_id, str) and PBS_JOB_ID.fullmatch(job_id)})
    jobs = _query_jobs(selected, history)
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
