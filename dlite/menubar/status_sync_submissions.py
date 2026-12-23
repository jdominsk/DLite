"""Read pool or simulation submission receipts on the login host (Python 3.9+)."""

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3

if __package__:
    from .status_sync_polaris import discover_pbs_jobs
    from .status_sync_store import read_site, reconcile_site


_SUBMISSION_JOB_IDS = {
    "pbs": re.compile(r"[0-9]+\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*"),
    "slurm": re.compile(r"[0-9]+"),
}


def _submission_root(path):
    if isinstance(path, str) and path.startswith("/") and "\0" not in path:
        return os.path.realpath(path)
    return None


def _valid_submission(receipt, job_pattern):
    job_id, stamp = receipt["job_id"], receipt["submitted_at"]
    if not isinstance(job_id, str) or not job_pattern.fullmatch(job_id):
        return False
    if not isinstance(stamp, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", stamp):
        return False
    try:
        datetime.fromisoformat(stamp[:-1])
    except ValueError:
        return False
    return ((receipt["nodes"] is None or type(receipt["nodes"]) is int and receipt["nodes"] > 0)
            and all(receipt[key] is None or isinstance(receipt[key], str) for key in ("dependency", "walltime")))


def lookup_submissions(machine, scheduler, project_uid, targets):
    """An unavailable or unrelated operations database contributes no evidence."""
    if not targets or scheduler not in _SUBMISSION_JOB_IDS or not machine or not project_uid:
        return {}
    matches = {}
    try:
        home = Path(os.environ.get("DLITE_HOME") or "~/.dlite").expanduser()
        db = (home / "operations.sqlite").absolute()
        if not db.is_file():
            return {}
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            conn.row_factory = sqlite3.Row
            for target in targets:
                if not isinstance(target, dict):
                    continue
                uid, kind = target.get("target_uid"), target.get("target_kind")
                root = _submission_root(target.get("root"))
                if not root or not isinstance(uid, str) or not uid or kind not in ("pool", "simulation"):
                    continue
                rows = conn.execute(
                    "SELECT root, job_id, submitted_at, dependency, nodes, walltime FROM submissions "
                    "WHERE machine=? AND scheduler=? AND project_uid=? AND target_uid=? AND target_kind=? "
                    "ORDER BY submitted_at DESC, job_id DESC",
                    (machine, scheduler, project_uid, uid, kind),
                )
                receipts = []
                for row in rows:
                    receipt = dict(row)
                    if (_submission_root(receipt.pop("root")) == root
                            and _valid_submission(receipt, _SUBMISSION_JOB_IDS[scheduler])):
                        receipts.append(receipt)
                        if len(receipts) == 16:
                            break
                if receipts:
                    matches[uid] = receipts
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return {}
    return matches


def choose_submission(submissions, states):
    """Use scheduler-confirmed jobs only. Never resolve competing jobs by age."""
    running = [row for row in submissions if states.get(row["job_id"]) == "RUNNING"]
    if running:
        return running[0] if len(running) == 1 else None
    pending = {row["job_id"]: row for row in submissions if states.get(row["job_id"]) == "PENDING"}
    if not pending:
        return None
    # Require one connected chain, excluding cycles and unrelated queued jobs.
    children = {}
    for job_id, row in pending.items():
        dependency = row.get("dependency") or ""
        kind, _, parent = dependency.partition(":")
        if parent.isdecimal() and parent not in pending:
            matches = [j for j in pending if j.split(".", 1)[0] == parent]
            if len(matches) == 1:
                parent = matches[0]
        if kind in ("afterok", "afterany", "afternotok") and parent in pending:
            if parent in children:
                return None
            children[parent] = job_id
    heads = pending.keys() - set(children.values())
    if len(heads) != 1:
        return None
    head = cursor = heads.pop()
    while cursor in children:
        cursor = children.pop(cursor)
    return pending[head] if not children else None


def shared_pbs_reader(collect, records, history):
    """Use one exact-ID query for claims and receipts, scoped to one refresh."""
    registered = {row["job_id"] for group in records.values() for row in group}
    jobs = None

    def read(job_ids):
        nonlocal jobs
        if jobs is None:
            jobs = collect(sorted(registered.union(job_ids)), history=history)["observations"]
        selected = set(job_ids)
        matches = [j for j in jobs if j["job_id"] in selected]
        return {"observations": matches, "checked": len(selected), "skipped": len(selected) - len(matches)}
    return read


def attach_submissions(result, records, scheduler, targets, reader, *, discover=False):
    """Join scheduler-confirmed submissions to existing registered targets only.

    A queued allocation can date a waiting pool member. Only the worker
    reader can establish that member's claim, progress, restart or exit.
    """
    if not records:
        return result
    job_ids = {row["job_id"] for group in records.values() for row in group}
    if scheduler == "pbs":
        jobs = {j["job_id"]: j for j in reader(sorted(job_ids))["observations"]}
    elif targets[0]["target_kind"] == "pool":
        jobs = {job: {"status": state, "job_state": state}
                for job, state in reader(job_ids).items()}
    else:
        # Reuse the folder reader's exact Slurm working directory match.
        directories = {t["root"] for t in targets}
        jobs = {}
        for directory, rows in reader(directories, job_ids).items():
            for job, state, _, started in rows:
                jobs[job] = {"status": state, "job_state": state, "run_dir": directory}
                if state == "RUNNING" and started not in ("N/A", "Unknown"):
                    jobs[job]["status_at"] = started + "Z"
    states = {job: j["status"] for job, j in jobs.items()}
    observations = result["observations"]
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    pools = {}
    for target in targets:
        uid = target["target_uid"]
        receipts = records.get(uid, [])
        receipt = choose_submission(receipts, states)
        if not receipt:
            continue
        job = jobs[receipt["job_id"]]
        if job.get("run_dir", target["root"]) != target["root"]:
            continue
        details = {"submission_uid": uid, "submitted_at": receipt["submitted_at"],
                   "job_id": receipt["job_id"], "job_state": job["job_state"],
                   "observed_at": checked_at}
        # A submitted successor may still be held. Show its recorded identity
        # without treating the successor as the current allocation.
        parent = receipt["job_id"]
        aliases = {parent, parent.split(".", 1)[0]}
        children = [r["job_id"] for r in receipts if r["job_id"] != parent
                    and (r.get("dependency") or "").partition(":")[2] in aliases]
        if children:
            details["dependent_job_ids"] = children
        if target["target_kind"] == "pool":
            pools[target["pool_path"]] = (job["status"], details)
            continue

        # One standalone run per directory. Do not mix in log evidence
        # from an older attempt or replace a different live job.
        old = next((item for item in observations if
                    item.get("run_dir") == target["root"] or
                    (target.get("job_id") and item.get("job_id") == target["job_id"])), None)
        if old is not None:
            if old.get("status") in ("PENDING", "RUNNING") and old.get("job_id") != receipt["job_id"]:
                continue
            if old.get("status") not in ("PENDING", "RUNNING") and (
                    old.get("status_at") or "") >= receipt["submitted_at"]:
                continue
            observations.remove(old)
        observations.append({**details, "run_dir": target["root"], "status": job["status"],
                             "status_at": job.get("status_at") or receipt["submitted_at"]})
    for row in observations:
        allocation = pools.get(row.get("pool_path"))
        if not allocation:
            continue
        state, details = allocation
        if state == "PENDING" and row["status"] in ("PENDING", "TORUN", "RESTART"):
            row.update(details, status="PENDING", status_at=details["submitted_at"])
        elif (state == "RUNNING" and row["status"] in ("RUNNING", "CLAIMED")
              and row.get("job_id") == details["job_id"] and row.get("job_state") == "RUNNING"):
            row.update(details, status="RUNNING")
    # An inconclusive scheduler reply must not replace the last confirmed
    # queued job with a fresh-looking observation of an idle worker row.
    unresolved = {t["pool_path"] for t in targets if "pool_path" in t
                  and records.get(t["target_uid"]) and t["pool_path"] not in pools}
    if discover:
        # A new native submission may follow an expired recorded allocation.
        result["unresolved_pools"] = unresolved
        result["allocations"] = [dict(target, **jobs[r["job_id"]], submitted_at=r["submitted_at"])
                                 for target in targets for r in records.get(target["target_uid"], [])
                                 if r["job_id"] in jobs]
    else:
        observations[:] = [r for r in observations if r.get("pool_path") not in unresolved
                           or r.get("status") not in ("PENDING", "TORUN", "RESTART")]
    result["skipped"] = result["checked"] - len(observations)
    return result


def _site_jobs(scope, records, result, reserved):
    """Fill gaps in the submission ledger without assigning an allocation to every worker."""
    observations = result["observations"]
    unresolved = result.pop("unresolved_pools", set())
    candidates = []
    for target in scope:
        uid = target["target_uid"]
        if target["target_kind"] == "pool":
            workers = [r for r in observations if r.get("pool_path") == target["pool_path"]]
            # No matching worker row means the DB or its identity was not verified.
            if not workers or any(r.get("submission_uid") for r in workers):
                continue
            active = {r["job_id"] for r in workers if r.get("job_id") and r["status"] in ("RUNNING", "CLAIMED")}
            finished = {r["job_id"] for r in workers if r.get("job_id") and r.get("finished_at")}
            if len(active) > 1:
                continue
            if active:
                target = dict(target, job_id=next(iter(active)))
            elif len(finished) == 1:
                target = dict(target, finished_id=next(iter(finished)))
        elif not target.get("discover") and not target.get("job_id"):
            continue
        elif any(r.get("submission_uid") == uid for r in observations):
            continue
        if any(r["job_id"] == target.get("job_id") for r in records.get(uid, [])):
            continue
        candidates.append(target)

    discovered = discover_pbs_jobs(candidates) if candidates else {}
    jobs = result.pop("allocations", [])
    for target in candidates:
        uid = target["target_uid"]
        job = discovered.get(uid)
        if not job or job["job_id"] in reserved:
            continue
        if target["target_kind"] == "pool":
            unresolved.discard(target["pool_path"])
            # A queued job can date an unclaimed case. Its exit code can
            # never supersede a worker's own result or checkpoint.
            if job["status"] == "PENDING":
                for row in observations:
                    if row.get("pool_path") == target["pool_path"] and row["status"] in ("PENDING", "TORUN", "RESTART"):
                        row.update(submission_uid=uid, submitted_at=job["submitted_at"], job_id=job["job_id"],
                                   job_state=job["job_state"], status="PENDING", status_at=job["submitted_at"],
                                   observed_at=job["observed_at"])
        elif target.get("discover"):
            # Exact registered logs can provide stronger terminal evidence.
            old = next((r for r in observations if r.get("run_dir") == target["root"]), None)
            if old is not None:
                if (old.get("status_at") or "")[:19] >= job["submitted_at"][:19]:
                    continue
                observations.remove(old)
            observations.append(dict(job, submission_uid=uid, evidence="PBS job " + job["job_id"]))
        jobs.append({**target, **job})
    observations[:] = [r for r in observations if r.get("pool_path") not in unresolved
                       or r.get("status") not in ("PENDING", "TORUN", "RESTART")]
    return jobs


def _site_rows(groups, result):
    """Index only checked cases. Unchecked optional siblings retain their prior evidence."""
    counts = result.get("pool_counts", [result["checked"]])
    rows = {}
    for group, count in zip(groups, counts):
        for uid, identity in group[:count]:
            _, target_uid, _, pool, case, directory, _, job = identity
            if pool:
                matches = [r for r in result["observations"] if r.get("pool_path") == pool
                           and (case is None or str(r.get("case_id")) == case)
                           and (directory is None or r.get("run_dir") == directory)]
            elif job:
                matches = [r for r in result["observations"] if r.get("job_id") == job
                           or r.get("submission_uid") == target_uid]
            else:
                matches = [r for r in result["observations"] if r.get("run_dir") == directory
                           and r.get("case_id") == case]
            rows[uid] = (json.dumps(identity), matches[0] if len(matches) == 1 else None)
    return rows


def pull_site(project, groups):
    """Step two can be retried independently without any new PBS or worker queries."""
    keys = {uid: json.dumps(identity) for group in groups for uid, identity in group}
    try:
        observations = read_site("polaris", project, keys)
    except (OSError, ValueError, sqlite3.Error):
        return {"site_error": "read reconciled observations"}
    return {"observations": observations, "checked": len(keys), "skipped": len(keys) - len(observations),
            "pool_counts": [len(group) for group in groups], "unreadable_pools": 0}


def reconcile_polaris(project, groups, scope, receipts, result, schema, phase, reserved):
    """Step one runs on the login node. A normal refresh then reads the committed records."""
    jobs = _site_jobs(scope, receipts, result, reserved)
    rows = _site_rows(groups, result)
    try:
        saved = reconcile_site("polaris", project, jobs, rows, schema=schema, preview=phase == "preview")
        if phase == "refresh":
            saved["observations"] = read_site("polaris", project, {u: r[0] for u, r in rows.items()})
        elif phase == "reconcile":
            saved["observations"] = []
    except (OSError, ValueError, sqlite3.Error):
        return {"site_error": "reconcile remote observations"}
    result.update(saved)
    result["skipped"] = result["checked"] - len(result["observations"])
    return result
