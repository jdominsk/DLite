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


POOL_SCHEMAS = (("runs", "run_dir"), ("cases", "out_dir"))
JOB_ID = re.compile(r"[0-9]+(?:_[0-9]+)?")
PBS_POOL_JOB_ID = re.compile(r"[0-9]+(?:\[[0-9]+\])?\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*")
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


def _pool_document(path, limit):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing pool identity file.")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Oversized pool identity file.")
    info = json.loads(raw)
    if not isinstance(info, dict):
        raise ValueError("Invalid pool identity file.")
    return info


def _legacy_pool_inputs(pool, root):
    """Resolve a missing marker UID only with a matching manifest or import packet."""
    uid = pool["marker_uid"]
    manifest = root / "pool_manifest.json"
    if manifest.exists():
        info = _pool_document(manifest, 1024 * 1024)
        if info.get("pool_uid") != uid or info.get("run_root") != str(root):
            raise ValueError("Pool manifest has a different UID or root.")
        cases = info.get("cases")
    else:
        packet = _pool_document(root / "datamak_lite.json", 1024 * 1024)
        entities = packet.get("entities")
        if packet.get("root_uid") != uid or not isinstance(entities, list):
            raise ValueError("Pool packet has a different root UID.")
        parents = [e for e in entities if isinstance(e, dict) and e.get("uid") == uid]
        if (len(parents) != 1 or parents[0].get("type") not in ("pool", "simulation_pool")
                or parents[0].get("path") != str(root)):
            raise ValueError("Pool packet has no unique matching pool.")
        info = parents[0].get("metadata")
        cases = [e.get("metadata") for e in entities if isinstance(e, dict)
                 and e.get("type") in ("run", "simulation", "simulation_segment")]
    if (not isinstance(info, dict) or info.get("machine") != pool["machine"]
            or info.get("project_uid") != pool["project_uid"] or info.get("pool_uid", uid) != uid
            or not isinstance(cases, list)):
        raise ValueError("Pool identity does not match the registered project.")
    inputs = {}
    for case in cases:
        if isinstance(case, dict) and isinstance(case_id := case.get("case_id"), str):
            inputs[case_id] = None if case_id in inputs else _absolute(str(root), case.get("input_path"))
    return inputs


def _check_marker(pool, db_path, pbs=False):
    """Confirm an inferred path against this exact project, pool and remote root."""
    if pool.get("marker_uid") is None:
        return None
    if not pool.get("project_uid") or not pool["marker_uid"] or db_path.name != "pool.db" or db_path.is_symlink():
        raise ValueError("Invalid inferred database.")
    info = _pool_document(db_path.with_name("datamak_pool.json"), 65536)
    # Original cases/<id> markers can predate the explicit machine field.
    if pbs and not info.get("machine") and any(
            case.get("run_dir") != str(db_path.parent / "cases" / str(case.get("case_id")))
            for case in pool["cases"]):
        raise ValueError("Missing machine on inferred PBS pool.")
    if (info.get("project_uid") != pool["project_uid"] or info.get("pool_root") != str(db_path.parent)
            or (pool.get("machine") and info.get("machine", pool["machine"]) != pool["machine"])
            or info.get("pool_db") not in ("pool.db", "./pool.db", str(db_path))):
        raise ValueError("Pool identity does not match the registered project.")
    if pbs and "pool_uid" not in info and pool.get("machine") and info.get("machine") == pool["machine"]:
        return _legacy_pool_inputs(pool, db_path.parent)
    if info.get("pool_uid") != pool["marker_uid"]:
        raise ValueError("Pool marker has a different UID.")
    return None


def _absolute(root, value):
    if isinstance(value, str) and value and "\x00" not in value:
        return posixpath.normpath(posixpath.join(root, value))
    return None


def _segment_logs(output, row, status, root):
    """A finish records its log. An active claim can still point to a previous log."""
    if status in FINISHED:
        log = _absolute(root, row.get("stdout_log"))
        if log and (not row.get("stderr_log") or _absolute(root, row["stderr_log"]) == log):
            yield Path(log)
        return
    with os.scandir(output) as entries:
        for index, entry in enumerate(entries):
            if index >= 256:
                raise ValueError("Too many segments for a unique bounded lookup.")
            if entry.name.startswith("job_") and entry.is_dir(follow_symlinks=False):
                yield Path(entry.path) / "run.log"


def _legacy_pbs_segment(conn, row, status, root, run_dir):
    """Bind a legacy worker to one log header inside the current claim."""
    if (status != "RUNNING" and status not in FINISHED) or type(row.get("worker_id")) is not int:
        return None
    output = _absolute(root, row["output_path"])
    if output != posixpath.join(run_dir, "output") or not run_dir.startswith(root + "/"):
        return None
    output = Path(output)
    if not output.resolve().is_relative_to(Path(root).resolve()) or output.is_symlink():
        return None
    events = conn.execute(
        "SELECT event, worker_id, created_at FROM events WHERE run_id=? "
        "AND event IN ('CLAIM','FINISH','RECOVER','ATTEMPT') ORDER BY id DESC LIMIT 2", (row["id"],)
    ).fetchall()
    expected = [("CLAIM", row["worker_id"], row["claimed_at"])]
    if status in FINISHED:
        expected.insert(0, ("FINISH", row["worker_id"], row.get("finished_at")))
    if [tuple(event) for event in events[:len(expected)]] != expected:
        return None
    claimed = datetime.fromisoformat(row["claimed_at"].replace("Z", "+00:00"))
    if claimed.tzinfo is None:
        return None
    match = None
    for log in _segment_logs(output, row, status, root):
        segment = log.parent
        job = re.fullmatch(r"job_([0-9]+)_[A-Za-z0-9_-]+", segment.name)
        if (not job or segment.parent != output or log.name != "run.log" or segment.is_symlink()
                or log.is_symlink() or not log.is_file() or log.stat().st_mtime < claimed.timestamp()
                or segment.stat().st_mtime < claimed.timestamp()):
            continue
        with log.open("rb") as stream:
            header = stream.readline(512).decode("ascii")
        fields = re.fullmatch(r"pbs_job_id=(\S+) hostfile=worker-([0-9]{1,9})\n", header)
        if not fields or int(fields[2]) != row["worker_id"]:
            continue
        if (match or not PBS_POOL_JOB_ID.fullmatch(fields[1]) or fields[1].split(".", 1)[0] != job[1]):
            return None
        match = (fields[1], segment)
    return match


def _segment_checkpoint(row, status, root, segment):
    """A carried-over restart is not a checkpoint of this worker segment."""
    path = _absolute(root, row.get("restart_path"))
    if status != "INTERRUPTED" or row.get("exit_code") != 0 or not path:
        return None
    checkpoint = Path(path)
    # The launcher resolves the pool root, e.g. /grand can be a filesystem
    # alias for /lus/grand/projects. Compare directories and keep its spelling.
    output = segment / "output"
    if (not output.is_symlink() and checkpoint.parent.samefile(output)
            and not checkpoint.is_symlink() and (checkpoint / "md.idx").is_file()):
        return path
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


def _details(conn, row, status, root, run_dir, input_layout, segment_checkpoint=None):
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
    path = segment_checkpoint or _absolute(root, row.get("checkpoint_path"))
    if not segment_checkpoint and (input_layout or (path and "/attempts/" in path)):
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


def _read_pool(pool, *, pbs=False):
    """Read every requested worker row. Only explicit recovery may inspect case files."""
    cases = pool["cases"]
    recovery_count = pool.get("required_count", len(cases)) if pool.get("recover") is True else 0
    if type(recovery_count) is not int or not 0 <= recovery_count <= len(cases):
        recovery_count = 0
    db_path = Path(pool["path"])
    marker_inputs = _check_marker(pool, db_path, pbs)
    uri = db_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        schema = pool_schema(conn)
        if schema is None:
            return [], len(cases)
        table, directory, columns = schema
        status_times = set().union(*(columns_for_status(status) for status in ("RUNNING", "SUCCESS", "PENDING")))
        optional = sorted(columns & (status_times | DETAIL_FIELDS))
        if pbs and "pbs_job_id" in columns:
            optional.append("pbs_job_id")
        legacy_segments = (recovery_count > 0 and pbs and directory == "input_path"
                           and not columns.intersection({"job_id", "pbs_job_id", "slurm_job_id"})
                           and {"id", "output_path", "claimed_at", "worker_id"} <= columns)
        if legacy_segments:
            optional.extend(sorted(columns & {"output_path", "worker_id", "stdout_log", "stderr_log", "restart_path"}))
        fields = ", ".join(["case_id", directory, "status", *optional])
        observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rows = []
        for index, case in enumerate(cases):
            if marker_inputs is not None:
                expected = marker_inputs.get(case.get("case_id"))
                if not expected or expected != _absolute(str(db_path.parent), case.get("input_path")):
                    continue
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
            checkpoint = None
            if legacy_segments and index < recovery_count and isinstance(row.get("claimed_at"), str):
                try:
                    segment = _legacy_pbs_segment(conn, row, status, root, run_dir)
                    if segment:
                        job_id, directory_path = segment
                        checkpoint = _segment_checkpoint(row, status, root, directory_path)
                except (OSError, ValueError, RuntimeError, OverflowError, sqlite3.Error):
                    # A missing segment cannot invalidate other worker rows.
                    pass
            rows.append({
                "pool_path": pool["path"], "case_id": row["case_id"], "run_dir": run_dir,
                "status": status, "status_at": status_at, "observed_at": observed_at,
                **({"status_time_source": "updated_at"} if status_key == "updated_at" else {}),
                "job_id": job_id,
                **_details(conn, row, status, root, run_dir, directory == "input_path", checkpoint),
            })
        return rows, len(cases)


def read_worker_rows(pools, *, pbs):
    """Read the selected databases once, before batching active claims across projects."""
    rows = []
    pool_counts = []
    unreadable_pools = 0
    for pool in pools:
        try:
            observations, count = _read_pool(pool, pbs=pbs)
            rows.extend(observations)
        except (OSError, ValueError, RecursionError, sqlite3.Error):
            count = len(pool["cases"])
            unreadable_pools += 1
        pool_counts.append(count)
    job_ids = {row["job_id"] for row in rows if row["job_id"] and row["status"] in ACTIVE_CLAIMS}
    return job_ids, rows, pool_counts, unreadable_pools


def _worker_time(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return stamp if stamp.tzinfo else None
        except (ValueError, OverflowError):
            pass
    return None


def worker_result(job_states, rows, pool_counts, unreadable_pools, *, jobs=None):
    checked = sum(pool_counts)
    observations, reported_active = [], []
    for row in rows:
        row["job_state"] = job_states.get(row["job_id"])
        if jobs and row["status"] in ACTIVE_CLAIMS and row["job_state"] == "RUNNING":
            # A claim that predates this submission belongs to an older use of the number.
            job = jobs[row["job_id"]]
            claimed = _worker_time(row.get("started_at") or row.get("status_at"))
            submitted = _worker_time(job.get("submitted_at"))
            if claimed and submitted and claimed < submitted:
                row["job_state"] = None
        if row["status"] in ACTIVE_CLAIMS and row["job_state"] != "RUNNING":
            reported_active.append(row)
            continue
        observations.append(row)
    return {
        "observations": observations, "checked": checked, "skipped": checked - len(observations),
        "pool_counts": pool_counts, "unreadable_pools": unreadable_pools, "reported_active": reported_active,
    }


def collect_status(pools, pbs_reader=None):
    ids, *data = read_worker_rows(pools, pbs=pbs_reader is not None)
    states = _pbs_job_states(ids, pbs_reader) if pbs_reader is not None else active_job_states(ids)
    return worker_result(states, *data)
