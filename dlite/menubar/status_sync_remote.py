"""Read registered worker rows on an HPC login host, without solver dependencies."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import posixpath
import re
import sqlite3
import subprocess
from time import monotonic


POOL_SCHEMAS = (("runs", "run_dir"), ("cases", "out_dir"))
JOB_ID = re.compile(r"[0-9]+(?:_[0-9]+)?")
PBS_POOL_JOB_ID = re.compile(r"[0-9]+\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*")
ACTIVE_CLAIMS = {"RUNNING", "CLAIMED"}
FINISHED = {"SUCCESS", "DONE", "COMPLETED", "CRASHED", "ERROR", "FAILED", "INTERRUPTED"}
DETAIL_FIELDS = {
    "id", "attempt", "attempt_id", "slurm_job_id", "job_id", "exit_code", "stop_reason",
    "last_error", "checkpoint_path", "saved_step", "completed_step", "progress_at", "last_progress_check_utc",
}


def slurm_job_id(value):
    if value is None:
        return None
    value = str(value)
    return value if JOB_ID.fullmatch(value) else None


def _pbs_job_id(row):
    ids = {row.get(key) for key in ("pbs_job_id", "job_id") if row.get(key)}
    if len(ids) != 1:
        return None
    job_id = ids.pop()
    return job_id if isinstance(job_id, str) and PBS_POOL_JOB_ID.fullmatch(job_id) else None


def _pbs_job_states(job_ids, pbs_reader):
    """Confirm current claims only. An allocation ending does not finish each case."""
    if not job_ids:
        return {}
    states = {}
    for item in pbs_reader(sorted(job_ids))["observations"]:
        job_id = item["job_id"]
        if job_id in job_ids:
            running = item["job_state"] == "R" and item["status"] == "RUNNING"
            states[job_id] = "RUNNING" if running and job_id not in states else None
    return states


def active_job_states(job_ids):
    if not job_ids:
        return {}
    try:
        result = subprocess.run(
            ["squeue", "--noheader", "--array", "--format=%i|%T", "--jobs=" + ",".join(sorted(job_ids))],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8,
            check=False, env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode != 0:
        return {}
    states = {}
    for line in result.stdout.splitlines():
        job_id, _, state = line.strip().partition("|")
        if job_id in job_ids:
            states[job_id] = state if job_id not in states else None
    return states


def pool_schema(conn):
    schemas = []
    for table, directory in POOL_SCHEMAS:
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if table == "runs" and directory not in columns:
            directory = "input_path"
        if {"case_id", directory, "status"} <= columns:
            schemas.append((table, directory, columns))
    return schemas[0] if len(schemas) == 1 else None


def columns_for_status(status):
    if status in ACTIVE_CLAIMS:
        return ("start_time", "started_at", "claim_time", "claimed_at", "updated_at")
    if status in FINISHED:
        return ("end_time", "finished_at", "updated_at")
    return ("updated_at", "created_at")


def _check_marker(pool, db_path):
    """Confirm an inferred path against this exact project, pool and remote root."""
    if pool.get("marker_uid") is None:
        return
    marker = db_path.with_name("datamak_pool.json")
    if (not pool.get("project_uid") or not pool["marker_uid"] or db_path.name != "pool.db"
            or db_path.is_symlink() or not marker.is_file()):
        raise ValueError("Missing pool marker or invalid inferred database.")
    with marker.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("Oversized pool marker.")
    info = json.loads(raw)
    if (not isinstance(info, dict) or info.get("project_uid") != pool["project_uid"]
            or info.get("pool_uid") != pool["marker_uid"] or info.get("pool_root") != str(db_path.parent)
            or info.get("pool_db") not in ("pool.db", "./pool.db", str(db_path))):
        raise ValueError("Pool identity does not match the registered project.")


def _absolute(root, value):
    if isinstance(value, str) and value and "\x00" not in value:
        return posixpath.normpath(posixpath.join(root, value))
    return None


def _checkpoint_for_attempt(conn, row, path, run_dir, attempt):
    """A resumed worker can retain an earlier attempt's stop checkpoint."""
    if not path:
        return False
    match = re.search(r"/attempts/(\d+)/", path)
    if match:
        return bool(run_dir and path.startswith(run_dir + "/attempts/") and str(int(match[1])) == str(attempt))
    if attempt is None:
        return False
    # A non-attempt-specific path needs a matching save event in this claim.
    if row.get("id") is None:
        return False
    columns = {item["name"] for item in conn.execute("PRAGMA table_info(events)")}
    if not {"id", "run_id", "event", "message"} <= columns:
        return False
    latest = conn.execute(
        "SELECT event, message FROM events WHERE run_id=? AND event IN ('CLAIM','ATTEMPT','CHECKPOINT') "
        "ORDER BY id DESC LIMIT 1", (row["id"],),
    ).fetchone()
    return bool(latest and latest["event"] == "CHECKPOINT" and latest["message"] == row["checkpoint_path"])


def _details(conn, row, status, root, run_dir, input_layout):
    """Only return scalar metadata. Never open model inputs, outputs or checkpoints."""
    fields = {}
    attempt = row.get("attempt_id")
    if attempt is None:
        attempt = row.get("attempt")
    if (type(attempt) is int and attempt > 0) or (isinstance(attempt, str) and attempt.strip()):
        fields["attempt_id"] = attempt
    else:
        attempt = None
    started = row.get("started_at") or row.get("start_time")
    if isinstance(started, str):
        fields["started_at"] = started
    if status in FINISHED:
        ended = row.get("finished_at") or row.get("end_time")
        if isinstance(ended, str):
            fields["finished_at"] = ended
        if type(row.get("exit_code")) is int:
            fields["exit_code"] = row["exit_code"]
        reason = row.get("stop_reason") or row.get("last_error")
        if isinstance(reason, str) and reason.strip():
            fields["stop_reason"] = reason.strip().splitlines()[0][:240]
    if status not in FINISHED | ACTIVE_CLAIMS:
        return fields
    progress_at = row.get("progress_at") or row.get("last_progress_check_utc")
    if isinstance(progress_at, str):
        fields["progress_at"] = progress_at
    if type(row.get("completed_step")) is int and row["completed_step"] >= 0:
        fields["completed_step"] = row["completed_step"]
    path = _absolute(root, row.get("checkpoint_path"))
    if input_layout or (path and "/attempts/" in path):
        if (input_layout and status != "INTERRUPTED") or not _checkpoint_for_attempt(conn, row, path, run_dir, attempt):
            return fields
    if path:
        fields["checkpoint_path"] = path
    saved = row.get("saved_step")
    if type(saved) is int and saved >= 0:
        fields["saved_step"] = saved
    elif path and (match := re.search(r"\.checkpoint\.(\d{1,19})\.bp$", path)):
        fields["saved_step"] = int(match[1])
    return fields


def read_pool(pool):
    return _read_pool(pool)[0]


def _required_count(pool):
    count = len(pool["cases"])
    if "max_extra_db_bytes" not in pool:
        return count
    required = pool.get("required_count", 1)
    return min(count, required if type(required) is int and required > 0 else 1)


def _read_pool(pool, *, pbs=False):
    """Return matching rows and the number of cases actually checked."""
    cases = pool["cases"]
    required = _required_count(pool)
    deadline = monotonic() + 1 if required < len(cases) else None
    db_path = Path(pool["path"])
    _check_marker(pool, db_path)
    uri = db_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        schema = pool_schema(conn)
        if schema is None:
            return [], required
        if required < len(cases):
            # Use the same SQLite snapshot as the status rows, including WAL pages.
            limit = pool["max_extra_db_bytes"]
            pages = conn.execute("PRAGMA page_count").fetchone()[0]
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
            if type(limit) is not int or pages * page_size > limit:
                cases = cases[:required]
        table, directory, columns = schema
        status_times = set().union(*(columns_for_status(status) for status in ("RUNNING", "SUCCESS", "PENDING")))
        optional = sorted(columns & (status_times | DETAIL_FIELDS))
        if pbs and "pbs_job_id" in columns:
            optional.append("pbs_job_id")
        fields = ", ".join(["case_id", directory, "status", *optional])
        observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rows = []
        checked = 0
        for case in cases:
            # Selected cases are first and always checked. Only read optional
            # siblings if all selections matched and there is still time.
            if checked >= required and (len(rows) < required or monotonic() >= deadline):
                break
            checked += 1
            predicates, values = [], []
            if case_id := case.get("case_id"):
                predicates.append("case_id = ?")
                values.append(case_id)
            elif directory == "input_path":
                # Input decks can be shared. Require a unique pool-local ID.
                continue
            elif run_dir := case.get("run_dir"):
                relative = posixpath.relpath(run_dir, str(db_path.parent))
                if relative == ".." or relative.startswith("../"):
                    predicates.append(f"{directory} = ?")
                    values.append(run_dir)
                else:
                    predicates.append(f"{directory} IN (?, ?, ?)")
                    values.extend((run_dir, relative, f"./{relative}"))
            if not predicates:
                continue
            matches = conn.execute(
                f"SELECT {fields} FROM {table} WHERE {' AND '.join(predicates)} LIMIT 2",
                values,
            ).fetchall()
            if len(matches) != 1:
                continue
            row = dict(matches[0])
            status = row["status"]
            if not isinstance(status, str):
                continue
            status = status.strip().upper()
            status_key = next((key for key in columns_for_status(status) if row.get(key)), None)
            status_at = row.get(status_key)
            root = str(db_path.parent)
            run_dir = _absolute(root, row[directory])
            if directory == "input_path":
                expected = case.get("input_path")
                if not run_dir or not (expected or case.get("run_dir")):
                    continue
                if expected and _absolute(root, expected) != run_dir:
                    continue
                run_dir = posixpath.dirname(run_dir)
            if case.get("run_dir") and case["run_dir"] != run_dir:
                continue
            if type(row["case_id"]) not in (int, str) or (status_at and not isinstance(status_at, str)):
                continue
            job_id = _pbs_job_id(row) if pbs else slurm_job_id(row.get("slurm_job_id") or row.get("job_id"))
            rows.append({
                "pool_path": pool["path"], "case_id": row["case_id"], "run_dir": run_dir,
                "status": status, "status_at": status_at, "observed_at": observed_at,
                **({"status_time_source": "updated_at"} if status_key == "updated_at" else {}),
                "job_id": job_id,
                **_details(conn, row, status, root, run_dir, directory == "input_path"),
            })
        return rows, checked


def collect_status(pools, pbs_reader=None):
    rows = []
    pool_counts = []
    unreadable_pools = 0
    for pool in pools:
        try:
            observations, count = _read_pool(pool, pbs=pbs_reader is not None)
            rows.extend(observations)
        except (OSError, ValueError, RecursionError, sqlite3.Error):
            count = _required_count(pool)
            unreadable_pools += 1
        pool_counts.append(count)
    checked = sum(pool_counts)
    job_ids = {row["job_id"] for row in rows if row["job_id"] and row["status"] in ACTIVE_CLAIMS}
    job_states = _pbs_job_states(job_ids, pbs_reader) if pbs_reader is not None else active_job_states(job_ids)
    observations, reported_active = [], []
    for row in rows:
        row["job_state"] = job_states.get(row["job_id"])
        if row["status"] in ACTIVE_CLAIMS and row["job_state"] != "RUNNING":
            reported_active.append(row)
            continue
        observations.append(row)
    return {
        "observations": observations, "checked": checked, "skipped": checked - len(observations),
        "pool_counts": pool_counts, "unreadable_pools": unreadable_pools, "reported_active": reported_active,
    }
