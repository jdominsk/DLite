"""Orchestrate a single login-host check. Streamed with just the required readers."""

import os
import pwd
import sqlite3


def _batch_reader(machine, scheduler, ids, allocations, *, history_due=False):
    """Query this account once. Readers below see only the IDs requested by their target."""
    if scheduler == "pbs":
        snapshot = _owner_snapshot(machine=machine, batches=True) if history_due else None
        jobs = collect_status(ids, history=True, snapshot=snapshot)["observations"] if ids else []

        def lookup(requested):
            allowed = set(requested)
            selected = [row for row in jobs if row["job_id"] in allowed]
            return {"checked": len(requested), "observations": selected, "skipped": len(requested) - len(selected)}
    else:
        # A bare worker claim needs queue confirmation only. Its allocation's
        # exit cannot tell us how that worker finished.
        finished = set()
        terminal = cached_terminal_jobs(machine, scheduler, allocations, finished_pools=finished) if allocations else {}
        jobs = collect_slurm(ids, terminal=terminal, accounting=allocations - finished) if ids else {}

        def lookup(requested):
            return {job: jobs[job] for job in requested if job in jobs}
    return lookup


def _check_source(machine, scheduler, request, reader, phase, schema):
    project, groups = request["project"], request["groups"]
    source, targets = request["source"], request["targets"]
    if source == "prepared":
        return {"observations": [], "checked": 0, "skipped": 0}
    if phase == "sync":
        return pull_site(machine, scheduler, project, groups, known=request["known"])
    if source == "database":
        ids, *data = request["workers"]
        if scheduler == "pbs":
            jobs = {j["job_id"]: j for j in reader(ids)["observations"]}
        else:
            jobs = reader(ids)
        states = {jid: job["status"] for jid, job in jobs.items()}
        result = worker_result(states, *data, jobs=jobs)
    elif source in ("pbs", "polaris"):
        result = reader(targets)
    elif request["recover"] or not machine:
        result = collect_folder_status(targets, scoped=request["scoped"], recover=request["recover"])
    else:
        count = sum(map(len, groups))
        result = {"observations": [], "checked": count, "skipped": count}
    if not machine:
        return result
    scope, receipts = request["scope"], request["receipts"]
    if scope:
        attach_submissions(result, receipts, scheduler, scope, reader, machine=machine, discover=machine == "polaris")
    return reconcile_targets(machine, scheduler, project, groups, scope, receipts, result,
                             schema, phase, request["reserved"], known=request["known"])


def collect_batch(machine, scheduler, requests, phase, schema):
    """Gather exact job IDs across sources and projects before asking the scheduler."""
    ids, allocations = set(), set()
    for request in requests:
        if phase == "sync" or request["source"] == "prepared":
            continue
        if request["source"] == "database":
            workers = read_worker_rows(request["targets"], pbs=scheduler == "pbs")
            request["workers"] = workers
            ids.update(workers[0])
        elif request["source"] in ("pbs", "polaris"):
            ids.update(request["targets"])
        scope = request["scope"]
        receipts = lookup_submissions(machine, scheduler, request["project"], scope) if scope else {}
        request["receipts"] = receipts
        allocations.update(row["job_id"] for rows in receipts.values() for row in rows)
        allocations.update(target["job_id"] for target in scope if target.get("job_id"))
    modes = [r.get("history") for r in requests]
    reader = _batch_reader(machine, scheduler, ids | allocations, allocations, history_due="due" in modes)
    results = []
    for request in requests:
        try:
            result = _check_source(machine, scheduler, request, reader, phase, schema)
        except (OSError, ValueError, sqlite3.Error):
            result = {"site_error": "verify the requested records"}
        if "prepared" in request and "site_error" not in result:
            try:
                project = request["project"]
                result["registrations"] = read_preparations(machine, project, request["prepared"])
                result["cached"] = project_observations(machine, project, request["covered"],
                                                        scheduler=scheduler, known=request["known"])
            except (OSError, ValueError, sqlite3.Error):
                result["pull_error"] = True
        if phase == "refresh" and machine:
            try:
                result["login_owner"] = pwd.getpwuid(os.getuid()).pw_name
            except (KeyError, OSError):
                pass
        results.append(result)
    # Discovery can populate the owner cache for a later project in the batch.
    if any(modes):
        index = next(i for i, mode in enumerate(modes) if mode)
        try:
            cursor = next((r["cursor"] for r in requests if r.get("cursor")), None)
            inventory = collect_history(machine, scheduler, cursor=cursor, only_cached="due" not in modes)
            results[index]["inventory"] = inventory
            if inventory is not None and not inventory["complete"]:
                results[index]["history_error"] = True
        except (LookupError, OSError, ValueError, sqlite3.Error):
            results[index]["history_error"] = True
    return results
