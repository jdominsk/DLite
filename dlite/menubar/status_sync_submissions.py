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
    # A stored short ID or array parent is a receipt, not a unique live PBS job.
    "pbs": re.compile(r"[0-9]+(?:\[[0-9]+\])?\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*"),
    "slurm": re.compile(r"[0-9]+(?:_[0-9]+)?"),
}


def _submission_root(path):
    if (isinstance(path, str) and path.startswith("/") and not path.startswith("//")
            and "\0" not in path and ".." not in path.split("/")):
        root = os.path.normpath(path)
        if root != "/":
            return root
    return None


def _same_root(machine, left, right, *, receipt=False):
    left, right = _submission_root(left), _submission_root(right)
    if not left or not right:
        return False
    if left == right:
        return True
    if machine == "polaris":
        grand = "/lus/grand/projects/"
        if ((left.startswith(grand) and right == "/grand/" + left[len(grand):])
                or (right.startswith(grand) and left == "/grand/" + right[len(grand):])):
            return True
    return receipt and os.path.realpath(left) == os.path.realpath(right)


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
                    if (_same_root(machine, receipt.pop("root"), root, receipt=True)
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


def _receipt_time(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo:
                return stamp.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    return None


def _verified_job(machine, scheduler, target, receipt, job):
    """A scheduler number can be reused. Reject conflicting times or working directories."""
    if not job or job.get("job_id") != receipt["job_id"]:
        return None
    directory = job.get("run_dir")
    if (scheduler == "slurm" or directory is not None) and not _same_root(machine, directory, target["root"]):
        return None
    observed = _receipt_time(job.get("observed_at"))
    submitted = _receipt_time(job.get("submitted_at"))
    stamp = receipt.get("submitted_at") or job.get("submitted_at")
    recorded = _receipt_time(stamp)
    if (not observed or not recorded or recorded > observed
            or (not submitted and (scheduler == "slurm" or job.get("submitted_at") is not None))
            or (submitted and (submitted > observed or abs((submitted - recorded).total_seconds()) > 120))):
        return None
    changed = _receipt_time(job.get("status_at"))
    if job.get("status_at") is not None and (not changed or changed > observed
            or (submitted and changed < submitted) or (recorded - changed).total_seconds() > 120):
        return None
    started = _receipt_time(job.get("started_at")) or (changed if job["status"] == "RUNNING" else None)
    if target.get("job_id") == job["job_id"]:
        for field, current in (("submitted_at", submitted or recorded), ("started_at", started)):
            previous = _receipt_time(target.get(field))
            if previous and current and abs((current - previous).total_seconds()) > 120:
                return None
    if job["status"] not in ("PENDING", "RUNNING"):
        if not changed:
            return None
        if scheduler == "slurm" and (not started or not submitted <= started <= changed
                                      or _receipt_time(job.get("finished_at")) != changed):
            return None
    return dict(job, submitted_at=stamp, run_dir=target["root"])


def attach_submissions(result, records, scheduler, targets, reader, *, discover=False, machine=None):
    """Attach verified allocations separately from the results of individual workers."""
    pattern = _SUBMISSION_JOB_IDS[scheduler]
    owners = {}
    for target in targets:
        uid = target["target_uid"]
        ids = [r["job_id"] for r in records.get(uid, [])]
        if target.get("job_id"):
            ids.append(target["job_id"])
        for job_id in ids:
            if isinstance(job_id, str) and pattern.fullmatch(job_id):
                owners.setdefault(job_id, set()).add(uid)
    requested = sorted(job for job, uids in owners.items() if len(uids) == 1)
    if not requested:
        return result
    jobs = reader(requested)
    if scheduler == "pbs":
        jobs = {j["job_id"]: j for j in jobs["observations"]}
    observations = result["observations"]
    allocations, pools = [], {}
    for target in targets:
        uid = target["target_uid"]
        receipts = list(records.get(uid, []))
        exact = target.get("job_id")
        if exact and not any(r["job_id"] == exact for r in receipts):
            receipts.append({"job_id": exact})
        verified = {}
        for row in receipts:
            jid = row["job_id"]
            if owners.get(jid) != {uid} or jid not in jobs:
                continue
            job = _verified_job(machine, scheduler, target, row, jobs[jid])
            if job:
                verified[jid] = job
                allocations.append({**target, **job})
            elif (row.get("submitted_at") or jobs[jid].get("submitted_at")
                  or jobs[jid].get("run_dir") is not None
                  and not _same_root(machine, jobs[jid]["run_dir"], target["root"])):
                # Do not let an unverified raw exact-ID response bypass a receipt conflict.
                observations[:] = [r for r in observations if r.get("job_id") != jid
                                   or r.get("pool_path") and r["status"] not in ("RUNNING", "CLAIMED")]
        states = {jid: job["status"] for jid, job in verified.items()}
        receipt = choose_submission(receipts, states)
        if not receipt and target["target_kind"] == "simulation" and not any(
                state in ("PENDING", "RUNNING") for state in states.values()):
            # An exact terminal ID can coexist with earlier attempts. Never
            # pick between competing finishes by sorting their timestamps.
            candidate = exact or (receipts[0]["job_id"] if len(receipts) == 1 else None)
            if candidate in verified and all(
                    r["job_id"] == candidate or r["submitted_at"][:19] < verified[candidate]["submitted_at"][:19]
                    for r in receipts):
                receipt = next(r for r in receipts if r["job_id"] == candidate)
        if not receipt:
            continue
        parent = receipt["job_id"]
        job = verified[parent]
        details = {"submission_uid": uid, "submitted_at": job["submitted_at"],
                   "job_id": parent, "job_state": job["job_state"], "observed_at": job["observed_at"]}
        aliases = {parent, parent.split(".", 1)[0]}
        children = [r["job_id"] for r in receipts if r["job_id"] != parent
                    and (r.get("dependency") or "").partition(":")[2] in aliases]
        if children:
            details["dependent_job_ids"] = children
        if target["target_kind"] == "pool":
            pools[target["pool_path"]] = (job["status"], details)
            continue

        if exact and exact != parent:
            continue
        old = next((r for r in observations if r.get("run_dir") == target["root"]
                    or (exact and r.get("job_id") == exact)), None)
        if old is not None:
            if old.get("job_id") != parent and (old["status"] in ("PENDING", "RUNNING")
                    or (old.get("status_at") or "")[:19] >= job["submitted_at"][:19]):
                continue
            observations.remove(old)
        active = job["status"] in ("PENDING", "RUNNING")
        item = {**job, **details, "status_at": job.get("status_at") or job["submitted_at"]}
        if scheduler == "slurm":
            item["evidence"] = "Slurm working directory" if active else "Slurm accounting"
            if not active:
                item["evidence_kind"] = "slurm_accounting"
        elif not active:
            item["evidence_kind"] = "pbs_receipt"
        observations.append(item)
    result["allocations"] = allocations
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
    """Index only checked cases with an unambiguous match to their registered identity."""
    counts = result.get("pool_counts", [result["checked"]])
    rows = {}
    for group, count in zip(groups, counts):
        for uid, identity in group[:count]:
            _, target_uid, _, pool, case, directory, _, job = identity
            if pool:
                matches = [r for r in result["observations"] if r.get("pool_path") == pool
                           and r.get("submission_uid", target_uid) == target_uid
                           and (case is None or str(r.get("case_id")) == case)
                           and (directory is None or r.get("run_dir") == directory)]
            else:
                matches = [r for r in result["observations"] if not r.get("pool_path")
                           and r.get("case_id") == case and r.get("submission_uid", target_uid) == target_uid
                           and (not job or r.get("job_id") == job)
                           and (r.get("run_dir") == directory or (job and (not directory or not r.get("run_dir"))))]
            rows[uid] = (json.dumps(identity), matches[0] if len(matches) == 1 else None)
    return rows


def pull_site(machine, scheduler, project, groups, *, known=None):
    """Step two can be retried without any new scheduler or worker queries."""
    keys = {uid: json.dumps(identity) for group in groups for uid, identity in group}
    unchanged = []
    try:
        observations = read_site(machine, project, keys, scheduler=scheduler, known=known, unchanged=unchanged)
    except (OSError, ValueError, sqlite3.Error):
        return {"site_error": "read reconciled observations"}
    return {"observations": observations, "checked": len(keys), "skipped": len(keys) - len(observations),
            "unchanged": len(unchanged), "pool_counts": [len(group) for group in groups], "unreadable_pools": 0}


def reconcile_targets(machine, scheduler, project, groups, scope, receipts, result, schema, phase, reserved, *, known=None):
    """Step one runs on the login node. A normal refresh then reads the committed records."""
    if machine == "polaris" and scheduler == "pbs":
        jobs = _site_jobs(scope, receipts, result, reserved)
    else:
        jobs = result.pop("allocations", [])
    rows = _site_rows(groups, result)
    try:
        saved = reconcile_site(machine, project, jobs, rows, schema=schema, scheduler=scheduler, preview=phase == "preview")
        if phase == "refresh":
            unchanged = []
            saved["observations"] = read_site(machine, project, {u: r[0] for u, r in rows.items()},
                                              scheduler=scheduler, known=known, unchanged=unchanged)
            saved["unchanged"] = len(unchanged)
        elif phase == "reconcile":
            saved["observations"] = []
    except (OSError, ValueError, sqlite3.Error):
        return {"site_error": "reconcile remote observations"}
    result.update(saved)
    result["skipped"] = result["checked"] - len(result["observations"])
    return result
