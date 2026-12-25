"""Read exact PBS records and discover jobs for registered login-host directories."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import os
import re
import sqlite3
import subprocess
from time import monotonic

if __package__:
    from .status_sync_history import _add_history_receipts


PBS_JOB_ID = re.compile(r"[0-9]+(?:\[[0-9]+\])?\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*")
_PBS_HISTORY_ID = re.compile(r"[0-9]+(?:\[[0-9]*\])?\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*")
PBS_TERMINATED_SUBSTATE = 91
PBS_WALLTIME_EXIT = -29
PBS_DISCOVERY_LIMIT = 256
# Aurora's owner selection took over nine seconds during login-host calibration.
_PBS_HISTORY_TIMEOUTS = {"polaris": (3, 5), "aurora": (20, 14)}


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
    status = _pbs_terminal_status(_integer(job.get("substate")), exit_code)
    return (status, ended_at, exit_code) if status else None


def _pbs_terminal_status(substate, exit_code):
    # The terminal substate identifies qdel. OpenPBS reserves its negative
    # walltime exit status for a scheduler-enforced walltime limit.
    if substate == PBS_TERMINATED_SUBSTATE or exit_code == PBS_WALLTIME_EXIT:
        return "INTERRUPTED"
    if exit_code == 0:
        return "SUCCESS"
    if exit_code is not None and 0 < exit_code < 128:
        return "CRASHED"
    return None


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        fields[key] = None if key in fields else value
    return fields


def _query_jobs(job_ids, history, *, timeout=22):
    if not job_ids:
        return {}, True
    array = ["-t"] if any("[]" in job_id for job_id in job_ids) else []
    try:
        result = subprocess.run(
            ["qstat", "-f", "-F", "json", "-E", *(["-x"] if history else []), *array, *job_ids],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=False, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
        # A query that includes an expired job may return a nonzero status
        # while still reporting other exact IDs successfully in its JSON.
        response = json.loads(result.stdout.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}, False
    jobs = response.get("Jobs") if isinstance(response, dict) else None
    return (jobs, result.returncode == 0) if isinstance(jobs, dict) else ({}, False)


def _pbs_directory(path):
    if isinstance(path, str) and path.startswith("/") and "\0" not in path:
        root = os.path.realpath(path)
        if root != "/":
            return root
    return None


def _pbs_job_directory(job_id, job, normalize=_pbs_directory):
    """Prefer PBS_O_WORKDIR. Some sites omit the environment from qstat."""
    variables = job.get("Variable_List", {})
    if not isinstance(variables, dict):
        return None, None
    if "PBS_O_WORKDIR" in variables:
        return normalize(variables["PBS_O_WORKDIR"]), "pbs_workdir"

    # Without a working directory, require both default PBS stream names
    # on the exact submission host and in the same canonical directory.
    host, name = job.get("Submit_Host"), job.get("Job_Name")
    if (not isinstance(host, str) or not host or host != str(job.get("Job_Owner", "")).partition("@")[2]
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
        roots.add(normalize(directory))
    if len(roots) != 1:
        return None, None
    return roots.pop(), "pbs_output_paths"


def _select_owner_ids(owner, machine):
    """Keep the selection even when it is too large for directory matching."""
    try:
        selected = subprocess.run(
            ["qselect", "-x", "-u", owner], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=_PBS_HISTORY_TIMEOUTS[machine][0], check=False,
        )
        ids = selected.stdout.decode("utf-8").split()
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return [], False
    # qselect can report disabled history on stderr even with a zero exit.
    if selected.returncode:
        return [], False
    valid = list(dict.fromkeys(job_id for job_id in ids if _PBS_HISTORY_ID.fullmatch(job_id)))
    return valid, not getattr(selected, "stderr", None) and len(valid) == len(ids)


def _owner_details(owner, ids, complete, machine):
    """Fetch selected job details in batches under one shared time budget."""
    jobs = {}
    deadline = monotonic() + _PBS_HISTORY_TIMEOUTS[machine][1]
    for offset in range(0, len(ids), PBS_DISCOVERY_LIMIT):
        remaining = deadline - monotonic()
        if remaining <= 0:
            return jobs, False
        batch = ids[offset:offset + PBS_DISCOVERY_LIMIT]
        records, ok = _query_jobs(batch, history=True, timeout=remaining)
        requested = set(batch)
        # A parent describes an array, never a launch. Accept only its own elements.
        missing = requested.copy()
        for job_id, job in records.items():
            if not _PBS_HISTORY_ID.fullmatch(job_id) or "[]" in job_id:
                continue
            parent = re.sub(r"\[[0-9]+\]", "[]", job_id)
            if job_id not in requested and parent not in requested:
                continue
            if not isinstance(job, dict) or not isinstance(job.get("Job_Owner"), str):
                continue
            missing.discard(job_id)
            missing.discard(parent)
            if job["Job_Owner"].partition("@")[0] != owner:
                continue
            # Keep only the fields needed by discovery and history. Never cache
            # the submission command or the rest of the job environment.
            fields = ("Job_Owner", "Job_Name", "job_state", "ctime", "qtime", "stime", "obittime",
                      "queue", "depend", "Hold_Types", "comment",
                      "history_timestamp", "Exit_status", "substate", "Submit_Host", "Output_Path", "Error_Path")
            row = {name: job[name] for name in fields if name in job}
            for name, keys in (("Resource_List", ("nodect", "walltime")),
                               ("resources_used", ("walltime",)), ("estimated", ("start_time",))):
                values = job.get(name)
                if isinstance(values, dict):
                    row[name] = {k: values[k] for k in keys if k in values}
            variables = job.get("Variable_List", {})
            if not isinstance(variables, dict) or "PBS_O_WORKDIR" in variables:
                row["Variable_List"] = {"PBS_O_WORKDIR": variables.get("PBS_O_WORKDIR")
                                        if isinstance(variables, dict) else None}
            jobs[job_id] = row
        complete = complete and ok and not missing
    return jobs, complete


_PBS_OWNER_SNAPSHOT = None


def _owner_snapshot(*, machine="polaris", only_cached=False, batches=False):
    """Share both the owner selection and its details, independent of caller order."""
    import pwd

    global _PBS_OWNER_SNAPSHOT
    try:
        owner = pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):
        owner = ""
    key = (os.getpid(), machine, owner, subprocess.run)
    cache = _PBS_OWNER_SNAPSHOT
    if cache is None or cache["key"] != key or (__package__ and monotonic() - cache["saved"] >= 30):
        if only_cached:
            return None
        ids, complete = _select_owner_ids(owner, machine) if owner else ([], False)
        cache = {"key": key, "saved": monotonic(), "ids": ids, "complete": complete, "snapshot": None}
        _PBS_OWNER_SNAPSHOT = cache
    # Discovery alone never requests details for an oversized selection.
    # A due history check can still use these IDs without repeating qselect.
    if not batches and len(cache["ids"]) > PBS_DISCOVERY_LIMIT:
        return None
    if cache["snapshot"] is None and not only_cached:
        jobs, complete = _owner_details(owner, cache["ids"], cache["complete"], machine)
        cache["snapshot"] = (owner, datetime.now(timezone.utc), jobs, complete)
    return cache["snapshot"]


def _owner_jobs():
    """A partial reply or an array element cannot authorize discovery by directory."""
    snapshot = _owner_snapshot()
    if snapshot is None:
        return {}
    _, _, jobs, complete = snapshot
    if not complete or len(jobs) > PBS_DISCOVERY_LIMIT:
        return {}
    return {job_id: job for job_id, job in jobs.items() if "[" not in job_id and PBS_JOB_ID.fullmatch(job_id)}


def _history_path(path):
    """Normalize a location hint lexically. The directory might not exist."""
    if (isinstance(path, str) and path.startswith("/") and ".." not in path.split("/")
            and not any(ord(c) < 32 for c in path)):
        directory = os.path.normpath(path)
        if directory.strip("/"):
            return directory
    return None


def _pbs_display_state(state, substate, code):
    """Labels for allocations only. Do not change the reconciliation vocabulary."""
    if state in ("F", "X"):
        terminal = _pbs_terminal_status(substate, code)
        return {"SUCCESS": "Completed", "INTERRUPTED": "Terminated", "CRASHED": "Failed"}.get(terminal, "Unknown")
    return {"Q": "Pending", "W": "Pending", "H": "Held", "R": "Running", "E": "Finishing",
            "S": "Suspended", "U": "Suspended"}.get(state, "Unknown")


def _pbs_reason(job, state, dependency):
    comment = job.get("comment")
    if state == "H":
        if isinstance(job.get("Hold_Types"), str) and "u" in job["Hold_Types"]:
            return "User hold"
        if dependency:
            for clause in dependency.split(","):
                kind, _, parents = clause.partition(":")
                if kind in ("afterok", "afterany", "afternotok") and parents:
                    ids = ", ".join(p.partition(".")[0] for p in parents.split(":"))
                    condition = {"afterok": " to succeed", "afterany": " to finish", "afternotok": " to fail"}[kind]
                    return f"Waiting for {ids}{condition}"
    if state in ("Q", "W", "H") and isinstance(comment, str):
        return re.sub(r"^Not Running:\s*", "", comment)[:300]
    return None


def pbs_jobs(machine, *, only_cached=False):
    """Return the whole PBS selection, including holds and jobs without a start."""
    snapshot = _owner_snapshot(machine=machine, only_cached=only_cached, batches=True)
    if snapshot is None:
        return None
    owner, now, records, complete = snapshot
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    jobs = []
    for job_id, job in records.items():
        state = job.get("job_state")
        if not isinstance(state, str) or not state:
            complete = False
            continue
        submitted = _pbs_timestamp(job.get("ctime")) or _pbs_timestamp(job.get("qtime"))
        start = _pbs_timestamp(job.get("stime")) if state not in ("Q", "W", "H") else None
        end, code = None, None
        if state in ("F", "X"):
            end = _pbs_timestamp(job.get("obittime")) or _pbs_timestamp(job.get("history_timestamp"))
            code = _integer(job.get("Exit_status"))
        if (not submitted or submitted > now or (start and not submitted <= start <= now)
                or (end and not (start or submitted) <= end <= now)):
            complete = False
            continue
        path, _ = _pbs_job_directory(job_id, job, _history_path)
        fields = job.get("Resource_List", {})
        nodes = _integer(fields.get("nodect"))
        dep = job.get("depend")
        dependency = re.sub(r"@[^,:]+", "", dep) if isinstance(dep, str) else None
        name = job.get("Job_Name")
        row = dict(job_id=job_id, job_name=name if isinstance(name, str) else "", state=state, owner=owner, path=path,
                   submitted_at=submitted.strftime(stamp),
                   status=_pbs_display_state(state, _integer(job.get("substate")), code))
        for key, value in (("queue", job.get("queue")), ("elapsed", job.get("resources_used", {}).get("walltime")),
                           ("walltime", fields.get("walltime")), ("dependency", dependency),
                           ("reason", _pbs_reason(job, state, dependency))):
            if isinstance(value, str) and value:
                row[key] = value
        if nodes and nodes > 0:
            row["nodes"] = nodes
        if code is not None:
            row["exit_code"] = code
        if start:
            row["started_at"] = start.strftime(stamp)
        if end:
            row["ended_at"] = end.strftime(stamp)
        if state in ("Q", "W"):
            estimate = _pbs_timestamp(job.get("estimated", {}).get("start_time"))
            if estimate and estimate >= now:
                row["estimated_start"] = estimate.strftime(stamp)
        jobs.append(row)
    if jobs:
        _add_history_receipts(jobs, machine, "pbs", scheduler_view=True)
    return dict(machine=machine, owner=owner, checked_at=now.strftime(stamp), complete=complete, jobs=jobs)


def pbs_history(only_cached=False, *, machine="polaris"):
    """Return launched PBS jobs, independent of DLite project membership."""
    snapshot = _owner_snapshot(machine=machine, only_cached=only_cached, batches=True)
    if snapshot is None:
        return None
    owner, now, records, complete = snapshot
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    jobs = []
    for job_id, job in records.items():
        state = job.get("job_state")
        if state not in ("R", "S", "U", "E", "F", "X"):
            continue
        started = _pbs_timestamp(job.get("stime"))
        if not started and state in ("F", "X"):
            continue  # A job deleted while waiting can have a finish but no start.
        submitted = _pbs_timestamp(job.get("ctime")) or _pbs_timestamp(job.get("qtime"))
        if not submitted or not started or not submitted <= started <= now:
            complete = False
            continue
        path, source = _pbs_job_directory(job_id, job, _history_path)
        name = job.get("Job_Name")
        row = {"job_id": job_id, "owner": owner, "job_name": name if isinstance(name, str) else "",
               "submitted_at": submitted.strftime(stamp), "started_at": started.strftime(stamp),
               "state": state, "path": path, "source": source if path else None}
        if state in ("F", "X"):
            ended = _pbs_timestamp(job.get("obittime")) or _pbs_timestamp(job.get("history_timestamp"))
            if ended and started <= ended <= now:
                row["ended_at"] = ended.strftime(stamp)
            elif ended:
                complete = False
        jobs.append(row)
    if jobs:
        _add_history_receipts(jobs, machine, "pbs")
    return {"machine": machine, "owner": owner, "checked_at": now.strftime(stamp),
            "complete": complete, "jobs": jobs}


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


def collect_status(job_ids, history=True, *, snapshot=None):
    """Return confirmed states for the full PBS IDs already recorded locally."""
    selected = sorted({job_id for job_id in job_ids
                       if isinstance(job_id, str) and PBS_JOB_ID.fullmatch(job_id)})
    import pwd
    try:
        owner = pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):
        owner = None
    # An hourly owner inventory may already contain the requested exact IDs.
    # Missing IDs still get a targeted check, including after a partial reply.
    jobs = snapshot[2] if snapshot and snapshot[0] == owner else {}
    missing = [jid for jid in selected if jid not in jobs]
    if missing:
        extra, _ = _query_jobs(missing, history)
        jobs = {**jobs, **extra}
    observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    observations = []
    for job_id in selected:
        job = jobs.get(job_id)
        if not isinstance(job, dict) or ("Job_Owner" in job and str(job["Job_Owner"]).partition("@")[0] != owner):
            continue
        result = _pbs_status(job)
        if result is None:
            continue
        status, status_at, exit_code = result
        directory, _ = _pbs_job_directory(job_id, job, _history_path)
        submitted = _pbs_timestamp(job.get("ctime"))
        observations.append({
            **({"run_dir": directory} if directory else {}),
            **({"submitted_at": submitted.isoformat(timespec="seconds")} if submitted else {}),
            **({"substate": PBS_TERMINATED_SUBSTATE}
               if _integer(job.get("substate")) == PBS_TERMINATED_SUBSTATE else {}),
            "job_id": job_id, "job_state": job["job_state"], "status": status,
            "status_at": status_at.isoformat(timespec="seconds") if status_at else None,
            "observed_at": observed_at, "exit_code": exit_code,
        })
    return {
        "observations": observations, "checked": len(job_ids), "skipped": len(job_ids) - len(observations),
    }
