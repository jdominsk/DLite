"""Read selected GX worker rows on the Perlmutter login host."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import os
import posixpath
import re
import sqlite3
import subprocess


POOL_SCHEMAS = (("runs", "run_dir"), ("cases", "out_dir"))
JOB_ID = re.compile(r"[0-9]+(?:_[0-9]+)?")
ACTIVE_CLAIMS = {"RUNNING", "CLAIMED"}
FINISHED = {"SUCCESS", "DONE", "COMPLETED", "CRASHED", "ERROR", "FAILED", "INTERRUPTED"}


def slurm_job_id(value):
    if value is None:
        return None
    value = str(value)
    return value if JOB_ID.fullmatch(value) else None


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
        if {"case_id", directory, "status"} <= columns:
            schemas.append((table, directory, columns))
    return schemas[0] if len(schemas) == 1 else None


def columns_for_status(status):
    if status in ACTIVE_CLAIMS:
        return ("start_time", "started_at", "claim_time", "claimed_at", "updated_at")
    if status in FINISHED:
        return ("end_time", "finished_at", "updated_at")
    return ("updated_at", "created_at")


def read_pool(pool):
    db_path = Path(pool["path"])
    uri = db_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        schema = pool_schema(conn)
        if schema is None:
            return []
        table, directory, columns = schema
        status_times = set().union(*(columns_for_status(status) for status in ("RUNNING", "SUCCESS", "PENDING")))
        optional = sorted(columns & (status_times | {"slurm_job_id"}))
        fields = ", ".join(["case_id", directory, "status", *optional])
        observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rows = []
        for case in pool["cases"]:
            predicates, values = [], []
            if case_id := case.get("case_id"):
                predicates.append("case_id = ?")
                values.append(case_id)
            if run_dir := case.get("run_dir"):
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
            status_at = next((row.get(key) for key in columns_for_status(status) if row.get(key)), None)
            run_dir = row[directory]
            if isinstance(run_dir, str) and run_dir:
                run_dir = posixpath.normpath(posixpath.join(str(db_path.parent), run_dir))
            rows.append({
                "pool_path": pool["path"], "case_id": row["case_id"], "run_dir": run_dir,
                "status": status, "status_at": status_at, "observed_at": observed_at,
                "job_id": slurm_job_id(row.get("slurm_job_id")),
            })
        return rows


def collect_status(pools):
    rows = []
    checked = sum(len(pool["cases"]) for pool in pools)
    unreadable_pools = 0
    for pool in pools:
        try:
            rows.extend(read_pool(pool))
        except (OSError, ValueError, sqlite3.Error):
            unreadable_pools += 1
    job_states = active_job_states({row["job_id"] for row in rows if row["job_id"] and row["status"] in ACTIVE_CLAIMS})
    observations = []
    for row in rows:
        row["job_state"] = job_states.get(row["job_id"])
        if row["status"] in ACTIVE_CLAIMS and row["job_state"] != "RUNNING":
            continue
        observations.append(row)
    return {
        "observations": observations, "checked": checked, "skipped": checked - len(observations),
        "unreadable_pools": unreadable_pools,
    }
