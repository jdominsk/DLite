"""Login-side history of actual starts. Streamed with the selected scheduler reader."""

from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import pwd
import re
import sqlite3
import subprocess

if __package__:
    from dlite.core.hpc_history import SLURM_STARTED_STATES
    from .status_sync_slurm import _SLURM_ALLOCATION, _slurm_directory, _slurm_environment, _slurm_time


def _history_root_key(machine, path):
    if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
            or ".." in path.split("/") or any(ord(c) < 32 for c in path)):
        return None
    root = os.path.normpath(path)
    if machine == "polaris" and root.startswith("/grand/"):
        return "/lus/grand/projects/" + root[len("/grand/"):]
    return root if root != "/" else None


def _add_history_receipts(jobs, machine, scheduler):
    """Corroborate unique launches only. A missing operations DB does not hide history."""
    counts = Counter(row["job_id"] for row in jobs)
    try:
        home = Path(os.environ.get("DLITE_HOME") or "~/.dlite").expanduser()
        uri = (home / "operations.sqlite").absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            db.execute("BEGIN")
            for job in jobs:
                root_key = _history_root_key(machine, job["path"])
                if not root_key or counts[job["job_id"]] != 1:
                    continue
                rows = db.execute(
                    """SELECT project_uid, target_uid, target_kind, root, submitted_at FROM submissions
                       WHERE machine=? AND scheduler=? AND job_id=? LIMIT 2""",
                    (machine, scheduler, job["job_id"]),
                ).fetchall()
                if len(rows) != 1:
                    continue
                project, uid, kind, root, stamp = rows[0]
                if (kind not in ("pool", "simulation") or _history_root_key(machine, root) != root_key
                        or not all(isinstance(s, str) and s.strip() for s in (project, uid, stamp))):
                    continue
                try:
                    receipt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    submitted = datetime.fromisoformat(job["submitted_at"].replace("Z", "+00:00"))
                except ValueError:
                    continue
                if receipt.tzinfo and abs((submitted - receipt).total_seconds()) <= 120:
                    job.update(project_uid=project, target_uid=uid, target_kind=kind)
    except (sqlite3.Error, OSError, RuntimeError, ValueError):
        return


def _history_start(owner, cursor, now):
    """Use the previous complete check only for this login, allowing delayed accounting."""
    earliest = now - timedelta(days=14)
    if isinstance(cursor, dict) and cursor.get("owner") == owner:
        last = _slurm_time(cursor.get("complete_at"))
        if last:
            complete = datetime.fromisoformat(last.replace("Z", "+00:00"))
            if complete <= now:
                earliest = max(earliest, complete - timedelta(hours=6))
    return earliest.strftime("%Y-%m-%dT%H:%M:%S")


def _slurm_launch(line, machine, owner, checked):
    fields = line.split("|")
    if len(fields) != 10:
        raise ValueError("Incomplete accounting record.")
    jid, user, cluster, sluid, state, submitted, started, ended, name, directory = fields
    if "." in jid or not started or started in ("Unknown", "N/A", "None") or state == "PENDING":
        return None  # No steps, queue estimates or jobs cancelled before starting.
    if re.fullmatch(r"CANCELLED by [0-9]+", state):
        state = "CANCELLED"
    submit, start, end = map(_slurm_time, (submitted, started, ended))
    if (not _SLURM_ALLOCATION.fullmatch(jid) or user != owner or cluster != machine
            or state not in SLURM_STARTED_STATES or not submit or not start or not submit <= start <= checked
            or (ended not in ("", "Unknown", "N/A", "None") and not end)
            or (end and not start <= end <= checked)):
        raise ValueError("Inconsistent accounting record.")
    path = _slurm_directory(directory)
    if path and any(ord(c) < 32 for c in path):
        path = None
    row = {"job_id": jid, "owner": owner, "cluster": cluster, "job_name": name,
           "state": state, "submitted_at": submit, "started_at": start,
           "path": path, "source": "slurm_workdir" if path else None}
    if sluid not in ("", "Unknown", "N/A", "None"):
        row["sluid"] = sluid
    if end:
        row["ended_at"] = end
    return row


def slurm_history(machine, cursor=None):
    """One local-cluster accounting request. No worker files or step queries."""
    owner = pwd.getpwuid(os.getuid()).pw_name
    if not owner:
        raise ValueError("Cannot identify the Slurm account.")
    now = datetime.now(timezone.utc)
    command = [
        "sacct", "--local", "--noheader", "--allocations", "--array", "--duplicates", "--parsable2",
        "--user=" + owner, "--starttime=" + _history_start(owner, cursor, now),
        "--endtime=" + now.strftime("%Y-%m-%dT%H:%M:%S"),
        "--format=JobID,User,Cluster,SLUID,State,Submit,Start,End,JobName,WorkDir",
    ]
    checked = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    result = dict(machine=machine, owner=owner, checked_at=checked, complete=False, jobs=[])
    try:
        reply = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=12, check=False, env=_slurm_environment())
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return result
    result["complete"] = not reply.returncode and not reply.stderr.strip()
    launches = {}
    for line in reply.stdout.splitlines():
        if not line.strip():
            continue
        try:
            row = _slurm_launch(line, machine, owner, checked)
        except ValueError:
            result["complete"] = False
            continue
        if row is None:
            continue
        key = (row["job_id"], row["submitted_at"], row["started_at"], row.get("sluid"))
        if key in launches and launches[key] != row:
            result["complete"] = False
            launches[key] = None
        else:
            launches[key] = row
    result["jobs"] = [job for job in launches.values() if job]
    _add_history_receipts(result["jobs"], machine, "slurm")
    return result


def collect_history(machine, scheduler, *, cursor=None, only_cached=False):
    if scheduler == "pbs":
        if __package__:
            from .status_sync_polaris import pbs_history as read
        else:
            read = pbs_history
        result = read(machine=machine, only_cached=only_cached)
    elif scheduler == "slurm":
        result = None if only_cached else slurm_history(machine, cursor)
    else:
        raise ValueError("No history reader is configured for this scheduler.")
    if result is not None:
        # Only the login home itself may be resolved. WorkDir values are untrusted hints.
        home = os.path.expanduser("~")
        result["home_paths"] = sorted({home, os.path.realpath(home)})
    return result
