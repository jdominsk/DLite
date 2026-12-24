"""Read prepared allocations from the site's operations database (Python 3.9+)."""

from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3


# The streamed reader receives the same mapping from the local status command.
if __package__:
    from dlite.core.hpc_sites import SITES as _PREPARED_SITES
    from .status_sync_slurm import _slurm_terminal_status

_PREPARED_IDS = {
    # Match dlite_submit.job_number exactly. The SQL join retains every suffix and array index.
    "pbs": re.compile(r"[0-9]+(?:\[[0-9]*\])?(?:\.[A-Za-z0-9-]+)*"),
    "slurm": re.compile(r"[0-9]+"),
}


def _prepared_time(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo is not None:
                return stamp.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    return None


def _prepared_root(path):
    # Compare recorded paths without opening a simulation directory.
    if isinstance(path, str) and path.startswith("/") and "\0" not in path and ".." not in path.split("/"):
        root = os.path.normpath(path)
        if root.strip("/"):
            return root
    return None


def _prepared_state(scheduler, state, code):
    if scheduler == "slurm":
        if state in ("PENDING", "RUNNING"):
            return state
        return _slurm_terminal_status(state, code)
    if state != "F":
        return {"Q": "PENDING", "W": "PENDING", "R": "RUNNING"}.get(state)
    if code == 0:
        return "SUCCESS"
    if code == -29:
        return "INTERRUPTED"
    return "CRASHED" if type(code) is int and 0 < code < 128 else None


def _prepared_receipt(row, scheduler, submitted, now):
    receipt = {"job_id": row["job_id"], "submitted_at": row["submitted_at"]}
    if "job_state" not in row.keys() or not row["job_state"]:
        return receipt
    status = _prepared_state(scheduler, row["job_state"], row["exit_code"])
    observed = _prepared_time(row["observed_at"])
    changed = _prepared_time(row["status_at"])
    if (not status or not observed or not submitted <= observed <= now
            or (row["status_at"] is not None and (not changed or not submitted <= changed <= observed))
            or (status not in ("RUNNING", "PENDING") and not changed)
            or (row["exit_code"] is not None and type(row["exit_code"]) is not int)):
        return receipt
    return dict(receipt, job_state=row["job_state"], status=status, status_at=row["status_at"],
                observed_at=row["observed_at"], exit_code=row["exit_code"])


def read_preparations(machine, project_uid, targets):
    """Return one registration and any unambiguous allocation evidence per target.

    All rows come from a single read-only snapshot. A missing registration,
    a preparation without a receipt and a receipt without a state stay distinct.
    """
    results = [{"target_uid": t["target_uid"], "registered": False} for t in targets]
    scheduler = _PREPARED_SITES.get(machine)
    path = (Path(os.environ.get("DLITE_HOME") or "~/.dlite").expanduser() / "operations.sqlite").absolute()
    if not results or not scheduler or not project_uid or not path.is_file():
        return results
    now = datetime.now(timezone.utc)
    scope = machine, scheduler, project_uid
    counts = Counter(t["target_uid"] for t in targets)
    registered = {}
    candidates = defaultdict(list)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "prepared_jobs" not in tables:
            return results
        for target, result in zip(targets, results):
            uid, kind = target["target_uid"], target["target_kind"]
            root = _prepared_root(target["root"])
            prepared = _prepared_time(target["prepared_at"])
            if (not uid or counts[uid] != 1 or kind not in ("pool", "simulation")
                    or not root or not prepared or prepared > now):
                continue
            rows = db.execute(
                """SELECT root, prepared_at FROM prepared_jobs
                   WHERE machine=? AND scheduler=? AND project_uid=? AND target_kind=? AND target_uid=?""",
                (*scope, kind, uid),
            ).fetchmany(2)
            if (len(rows) == 1 and _prepared_root(rows[0]["root"]) == root
                    and _prepared_time(rows[0]["prepared_at"]) == prepared):
                result["registered"] = True
                registered[uid] = kind, root, prepared
        if not registered or "submissions" not in tables:
            return results
        fields = join = ""
        if "job_observations" in tables:
            fields = ", o.job_state, o.status_at, o.exit_code, o.observed_at"
            join = "LEFT JOIN job_observations o USING (machine, scheduler, job_id)"
        rows = db.execute(
            f"""SELECT s.target_uid, s.target_kind, s.root, s.job_id, s.submitted_at {fields}
                FROM submissions s {join}
                WHERE s.machine=? AND s.scheduler=? AND s.project_uid=?""", scope,
        )
        for row in rows:
            uid = row["target_uid"]
            if uid not in registered:
                continue
            kind, root, prepared = registered[uid]
            submitted = _prepared_time(row["submitted_at"])
            if (row["target_kind"] == kind and _prepared_root(row["root"]) == root
                    and isinstance(row["job_id"], str) and _PREPARED_IDS[scheduler].fullmatch(row["job_id"])
                    and submitted and prepared <= submitted <= now):
                candidates[uid].append(_prepared_receipt(row, scheduler, submitted, now))

    for result in results:
        jobs = candidates[result["target_uid"]]
        if len(jobs) > 1:
            # An unknown competitor could be current. Never choose a job by age.
            if any("status" not in j for j in jobs):
                continue
            jobs = [j for j in jobs if j["status"] in ("RUNNING", "PENDING")]
        if len(jobs) == 1:
            result.update(jobs[0])
    return results
