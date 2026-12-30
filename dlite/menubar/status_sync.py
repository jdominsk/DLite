"""Check registered HPC projects and save verified run statuses."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from dlite.adapters.codex_usage import codex_usage
from dlite.core.agent_usage import set_usage_enabled, usage_report
from dlite.core.hpc_history import history_cursor, history_due, save_history
from dlite.core.job_dashboard import refresh_jobs
from dlite.core.hpc_sites import HOSTS, SITES, STATUS_MACHINES, site_id
from dlite.core.job_preparation import PreparedJob, registered_preparations, save_preparation_checks
from dlite.core.job_tracking import tracking_info
from dlite.core.project_metadata import STATUS_SYNC_OBSERVATION
from dlite.core.repository import ReadOnlyRepository
from dlite.core.run_evidence import FOLLOW_UP_AFTER
from dlite.tools.dlite_submit import SCHEMA as SUBMISSION_SCHEMA

if __package__:
    from .folder_actions import FOLDER_ACTIONS, SCHEDULER_READERS, history_source, run_folder_action
    from .job_tracking import TRACKING_ACTIONS, run_tracking_action
    from .snapshot import machine_name, object_json, utc_stamp
    from .remote_quota import (CONNECT_OPTIONS, LOGIN_PYTHON, SSH_OPTIONS, connection_error,
                               connection_options, connection_status)
    from .run_review import save_pool_review, save_run_review
    from .status_sync_store import _site_promoted_id
    from .status_sync_apply import apply_status_sync, preview_status_sync
    from .status_sync_plan import (STATUS_SOURCES, StatusSyncPlan, poll_eligible, registered_project,
                                   resolve_plan, site_project_plan)
else:
    from folder_actions import FOLDER_ACTIONS, SCHEDULER_READERS, history_source, run_folder_action
    from job_tracking import TRACKING_ACTIONS, run_tracking_action
    from snapshot import machine_name, object_json, utc_stamp
    from remote_quota import (CONNECT_OPTIONS, LOGIN_PYTHON, SSH_OPTIONS, connection_error,
                              connection_options, connection_status)
    from run_review import save_pool_review, save_run_review
    from status_sync_store import _site_promoted_id
    from status_sync_apply import apply_status_sync, preview_status_sync
    from status_sync_plan import (STATUS_SOURCES, StatusSyncPlan, poll_eligible, registered_project,
                                  resolve_plan, site_project_plan)


DASHBOARD_SOURCES = tuple(dict.fromkeys((*STATUS_SOURCES, "selection", *STATUS_MACHINES)))


@dataclass
class SitePull:
    """Share one site database read and an optional owner history across sources."""
    jobs: tuple[PreparedJob, ...]
    covered: frozenset[str]
    registrations: list[dict] | None = None
    observations: dict | None = None
    error: bool = False
    known: dict[str, str] | None = None
    history_mode: str | None = None
    cursor: dict | None = None
    inventory: dict | None = None
    history_error: bool = False


def site_pull(plan):
    if plan.machine not in HOSTS:
        return None
    with ReadOnlyRepository(plan.database) as repo:
        jobs = tuple(job for job in registered_preparations(repo, plan.project_uid) if job.machine == plan.machine)
        known = {}
        # Reconfirm long-lived active evidence before the dashboard considers it stale.
        cutoff = utc_stamp((datetime.now(timezone.utc) - FOLLOW_UP_AFTER / 2).isoformat())
        for row in repo.list_entities(project_uid=plan.project_uid):
            item = object_json(row["metadata_json"]).get(STATUS_SYNC_OBSERVATION)
            if (isinstance(item, dict) and item.get("machine") == plan.machine
                    and item.get("site_host") == plan.host and item.get("local_status") == row["status"]
                    and isinstance(item.get("_site_token"), str) and len(item["_site_token"]) == 64
                    and (item.get("status") in {"SUCCESS", "DONE", "COMPLETED", "CRASHED", "ERROR", "FAILED"}
                         or (utc_stamp(item.get("observed_at")) or "") >= cutoff)):
                known[row["uid"]] = item["_site_token"]
    if plan.parts() or plan.run_uids:
        jobs = tuple(job for job in jobs if job.host == plan.host)
    elif len({job.host for job in jobs}) > 1:
        raise ValueError("Prepared jobs have conflicting SSH destinations. Select a simulation to check its site.")
    covered = frozenset(uid for part in plan.parts() for group in site_cases(part) for uid, _ in group)
    return SitePull(jobs, covered, known=known)


def unavailable(message, **details):
    return {"state": "unavailable", "message": message, **details}


def automatic_plan(plan):
    """Filter after resolving identities so a hidden duplicate stays ambiguous."""
    def eligible(case):
        return poll_eligible(case, plan.source)

    pools = []
    for pool in plan.pools:
        cases = tuple(case for case in pool.cases if eligible(case))
        if cases:
            required = sum(eligible(case) for case in pool.cases[:pool.required_count])
            if not pool.required_count or required:
                pools.append(replace(pool, cases=cases, required_count=required))
    return replace(plan, pools=tuple(pools),
                   folders=tuple(c for c in plan.folders if eligible(c) and (
                       c.standalone or (c.job_id and not plan.pbs))),
                   pbs_jobs=tuple(c for c in plan.pbs_jobs if eligible(c)))


def submission_targets(plan):
    """Supply only identities from the selected machine and registered project."""
    if plan.machine not in SITES:
        return []
    if plan.pools:
        return [{"target_uid": pool.pool_uid, "target_kind": "pool",
                 "root": str(Path(pool.path).parent), "pool_path": pool.path}
                for pool in plan.pools if pool.pool_uid]
    targets = []
    for case in plan.pbs_jobs or plan.folders:
        if not case.run_dir or case.case_id is not None or (plan.folders and not case.standalone):
            continue
        target = {"target_uid": case.uid, "target_kind": "simulation",
                  "root": case.run_dir, "job_id": case.job_id}
        prior = object_json(case.metadata_json).get(STATUS_SYNC_OBSERVATION)
        if case.job_id and isinstance(prior, dict) and prior.get("job_id") == case.job_id:
            target.update(submitted_at=prior.get("submitted_at"), started_at=prior.get("started_at"))
        elif case.job_id and case.started_at:
            target["started_at"] = case.started_at
        if plan.machine == "polaris" and plan.folders:
            if case.job_id:
                continue
            target.update(discover=True, updated_at=case.updated_at)
        targets.append(target)
    return targets


def site_cases(plan):
    """Bind each site observation to the same catalog identity on both passes."""
    if plan.pools:
        return [[(case.uid, ("pool", pool.pool_uid, str(Path(pool.path).parent), pool.path,
                              case.case_id, case.run_dir, case.input_path, None))
                 for case in pool.cases] for pool in plan.pools]
    return [[(case.uid, ("simulation", case.uid, case.run_dir, None, case.case_id,
                         case.run_dir, None, case.job_id)) for case in plan.pbs_jobs or plan.folders]]


def _remote_request(plan, pull, *, last, phase):
    machine = plan.machine
    if phase == "sync" or (plan.folders and machine in SITES and not plan.recover):
        # Identities suffice for database reads and registered standalone jobs.
        # Log paths belong only to an explicit file recovery.
        targets = []
    elif plan.source in {"polaris", "pbs"}:
        targets = [case.job_id for case in plan.pbs_jobs]
    elif plan.folders:
        targets = [
            {"run_dir": case.run_dir, "case_id": case.case_id, "status": case.status, "updated_at": case.updated_at,
             "logs": case.logs, "job_id": None if plan.pbs else case.job_id, "kind": case.kind,
             "started_at": case.started_at, "stdout_log": case.stdout_log, "stderr_log": case.stderr_log}
            for case in plan.folders
        ]
    else:
        targets = [
            {"path": pool.path, "marker_uid": pool.marker_uid, "project_uid": plan.project_uid, "machine": machine,
             **({"recover": True, "required_count": pool.required_count} if plan.recover else {}),
             "cases": [{"case_id": case.case_id, "run_dir": case.run_dir, "input_path": case.input_path}
                       for case in pool.cases]}
            for pool in plan.pools
        ]
    groups = site_cases(plan)
    scope = [] if phase == "sync" else submission_targets(plan)
    request = dict(source=plan.source, project=plan.project_uid, targets=targets, groups=groups,
                   scoped=plan.run_uids is not None, recover=plan.recover, scope=scope, known={},
                   reserved=sorted(plan.reserved_jobs) if plan.folders and scope else [])
    if pull:
        if last:
            request.update(prepared=[job.target() for job in pull.jobs], covered=sorted(pull.covered),
                           history=pull.history_mode, cursor=pull.cursor, known=pull.known or {})
        elif pull.known:
            request["known"] = {uid: pull.known[uid] for group in groups for uid, _ in group if uid in pull.known}
    return request


def _program(plan, requests, phase):
    """Bundle each applicable reader once, without requiring a DLite install on the login node."""
    machine = plan.machine if plan.machine in SITES else None
    scheduler = SITES.get(machine, "pbs" if plan.pbs else "slurm")
    readers = ["store", "submissions"] if machine else []
    if phase != "sync" and any(r["source"] != "prepared" for r in requests):
        if any(r["source"] == "database" for r in requests):
            readers.append("remote")
        if any(r["source"] == "folders" and (r["recover"] or not machine) for r in requests):
            readers.append("folders")
        if any(r.get("history") for r in requests):
            readers.append("history")
        else:
            readers.append(SCHEDULER_READERS[scheduler])
    if any("prepared" in r for r in requests):
        if scheduler == "slurm" and not {"slurm", "history"}.intersection(readers):
            readers.append("slurm")
        readers.append("prepared")
    readers.append("batch")
    pieces = ["from __future__ import annotations", "import json", f"_PREPARED_SITES = {SITES!r}"]
    for name in readers:
        code = (history_source(machine) if name == "history" else
                Path(__file__).with_name(f"status_sync_{name}.py").read_text(encoding="utf-8"))
        pieces.append(code.replace("from __future__ import annotations", ""))
    pieces.extend([f"requests = json.loads({json.dumps(requests, ensure_ascii=True)!r})",
                   f"results = collect_batch({machine!r}, {scheduler!r}, requests, {phase!r}, {SUBMISSION_SCHEMA!r})",
                   "print(json.dumps(results[0] if len(results) == 1 else results))"])
    return "\n".join(pieces) + "\n"


def _exchange(plan, requests, phase):
    machine = plan.machine
    label = machine_name(machine)
    host = plan.host or HOSTS.get(machine, machine)
    program = _program(plan, requests, phase)
    command = LOGIN_PYTHON
    timeout = 55 if any(r.get("history") == "due" for r in requests) else 35
    ssh_options = [option for option in SSH_OPTIONS if option != "-n"]
    # Reuse the quota connection and stream the helper to the login node.
    try:
        result = subprocess.run(
            ["/usr/bin/ssh", *ssh_options, *connection_options(host), host, command],
            input=program, capture_output=True, text=True, errors="replace", timeout=timeout,
            check=False, env={**os.environ, "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired:
        return unavailable(f"The {label} run status check timed out. Try again.")
    if result.returncode == 255:
        state, message = connection_error(machine, result.stderr)
        if state == "connect_required":
            connection_message = f"Connect to {host} in Terminal and retry."
            if machine == "perlmutter":
                connection_message += " Renew your NERSC SSH certificate with sshproxy if needed."
            return {
                "state": state, "message": connection_message,
                "ssh_host": host, "connect_args": [*CONNECT_OPTIONS, host],
            }
        return unavailable(message)
    if result.returncode in {126, 127}:
        return unavailable(f"{label} status checks need Python 3.9 or newer with SQLite on the login node.")
    if result.returncode != 0:
        return unavailable(f"The {label} login node could not check the registered simulations.")
    try:
        response = json.loads(result.stdout)
        if len(requests) == 1 and isinstance(response, dict):
            response = [response]
        if not isinstance(response, list) or len(response) != len(requests):
            raise ValueError("Invalid remote batch")
        return response
    except ValueError:
        return unavailable(f"{label} returned an unreadable run status response.")


def _validate_response(plan, pull, response, phase):
    label = machine_name(plan.machine)
    try:
        if not isinstance(response, dict):
            raise ValueError("Invalid remote response")
        if response.get("site_error"):
            return unavailable(f"{label} operations.sqlite could not {response['site_error']}. No local changes saved.")
        observations = response["observations"]
        checked = response["checked"]
        skipped = response["skipped"]
        reported = response.get("reported_active", []) if plan.source == "database" else []
        unreadable = response["unreadable_pools"] if plan.source == "database" else 0
        counts = {key: response[key] for key in ("reconciled", "discovered", "unchanged") if key in response}
        pool_counts = response.get("pool_counts", [checked] if len(plan.pools) == 1 else [])
        if (
            not isinstance(observations, list) or any(not isinstance(row, dict) for row in observations)
            or any(type(count) is not int or count < 0 for count in (checked, skipped, unreadable, *counts.values()))
            or not isinstance(reported, list) or len(reported) > skipped
            or any(not isinstance(row, dict) for row in reported)
            or checked != len(observations) + skipped
            or counts.get("unchanged", 0) > skipped - len(reported)
            or (plan.source in {"folders", "polaris", "pbs"} and checked != len(plan.folders or plan.pbs_jobs))
            or (plan.run_uids is not None and plan.pools and (
                not isinstance(pool_counts, list) or len(pool_counts) != len(plan.pools)
                or any(type(n) is not int or not pool.required_count <= n <= len(pool.cases)
                       for pool, n in zip(plan.pools, pool_counts))
                or sum(pool_counts) != checked))
        ):
            raise ValueError("Invalid remote response")
        if pull is not None:
            pull.error = bool(response.get("pull_error"))
            pull.registrations = response.get("registrations", [])
            pull.observations = response.get("cached", {})
        if pull is not None and pull.history_mode:
            pull.inventory = response.get("inventory")
            pull.history_error = bool(response.get("history_error"))
    except (KeyError, TypeError, ValueError):
        return unavailable(f"{label} returned an unreadable run status response.")
    if phase == "refresh" and response.get("login_owner"):
        counts["login_owner"] = response["login_owner"]
    return {"observations": observations, "checked": checked, "skipped": skipped,
            "reported_active": reported, "unreadable_pools": unreadable, "pool_counts": pool_counts, **counts}


def _read_batch(items, phase):
    if phase not in {"preview", "refresh", "reconcile", "sync"}:
        raise ValueError("Unknown remote monitoring phase.")
    requests = [_remote_request(plan, pull, last=last, phase=phase) for plan, pull, last in items]
    replies = _exchange(items[0][0], requests, phase)
    if isinstance(replies, dict):
        return [replies.copy() for _ in requests]
    return [_validate_response(plan, pull if last else None, reply, phase)
            for (plan, pull, last), reply in zip(items, replies)]


def read_remote(plan, *, phase="preview", pull=None):
    return _read_batch([(plan, pull, True)], phase)[0]


def check(plan, *, response=None):
    if response is None:
        response = read_remote(plan)
    if "observations" not in response:
        return response
    observations, reported = response["observations"], response["reported_active"]
    checked, skipped, unreadable = response["checked"], response["skipped"], response["unreadable_pools"]
    unchanged = response.get("unchanged", 0)
    skipped -= unchanged
    preview = preview_status_sync(plan, observations, checked=checked, skipped=skipped, reported_active=reported)
    if unchanged:
        preview["unchanged"] = unchanged
        if unchanged == checked:
            preview.update(state="current", message="The site database has no new status changes.")
    preview.update({key: response[key] for key in ("reconciled", "discovered", "login_owner") if key in response})
    if unreadable:
        preview["unreadable_pools"] = unreadable
        preview["message"] += f" Could not read {unreadable} recorded pool database(s)."
    if plan.source in {"polaris", "pbs"} and skipped:
        preview["pbs_unresolved"] = skipped
        preview["message"] += " PBS could not verify some recorded job IDs."
    return preview


def refresh(plan, *, config_dir=None, phase="refresh", response=None):
    """Save the verified observations from one check, rechecking local row versions."""
    if phase == "reconcile":
        remote = response if response is not None else read_remote(plan, phase=phase)
        if "reconciled" not in remote:
            return remote if "observations" not in remote else unavailable("Missing remote reconciliation result.")
        return {"state": "reconciled", "message": f"Reconciled remote observations on {machine_name(plan.machine)}.",
                "checked": remote["checked"], "skipped": remote["checked"] - remote["reconciled"],
                "discovered": remote["discovered"], "reconciled": remote["reconciled"]}
    result = check(plan, response=response if response is not None else read_remote(plan, phase=phase))
    if owner := result.pop("login_owner", None):
        if info := tracking_info(plan.machine, plan.host or HOSTS.get(plan.machine), owner, config_dir):
            result["tracking"] = info
    preview = result.pop("preview", None)
    if phase == "preview":
        return result
    if preview is None:
        return {**result, "recorded": 0, "applied": 0} if "checked" in result else result
    saved = apply_status_sync(plan, preview, config_dir=config_dir)
    skipped = result["skipped"] + saved["skipped"]
    message = saved["message"]
    if unreadable := result.get("unreadable_pools"):
        message += f" Could not read {unreadable} recorded pool database(s)."
    if result.get("pbs_unresolved"):
        message += " PBS could not verify some recorded job IDs."
    if plan.run_uid is not None:
        selected = saved.get("selected_status")
        if selected is not None:
            message = f"Verified status · {selected}"
        elif any(item["uid"] == plan.run_uid for item in result["reported_active"]):
            message = "The worker reported activity for this run without scheduler confirmation."
            saved["state"] = "unverified"
        else:
            message = "No fresh status could be saved for this simulation."
            saved["state"] = "unavailable"
    return {
        **result, **saved, "message": message, "skipped": skipped,
        **({"unverified": skipped} if plan.source != "database" else {}),
    }


def selection_plan(args, payload):
    """Resolve a frozen dashboard selection once per project, database and machine."""
    single = args.action == "refresh-run"
    if not isinstance(payload, dict):
        raise ValueError("Select simulations from the current project catalog.")
    uids = [payload.get("run_uid")] if single else payload.get("run_uids")
    machine = payload.get("machine")
    database = payload.get("database_path")
    prepared_only = payload.get("prepared_only") is True
    if (not isinstance(uids, list) or (not uids) != prepared_only
            or not all(isinstance(uid, str) and uid.strip() for uid in uids)
            or not isinstance(database, str) or not database.strip()
            or ((not single or machine is not None) and (not isinstance(machine, str) or not machine))):
        raise ValueError("Select simulations from the current project catalog.")
    if prepared_only:
        machine = site_id(machine)
        if machine not in HOSTS or args.action == "reconcile" or getattr(args, "recover_folders", False):
            raise ValueError("Select a supported site for prepared jobs.")
        _, catalog = registered_project(args.project_uid, args.config_dir)
        plan = StatusSyncPlan(args.project_uid, catalog, (), 0, "selection", machine=machine)
    else:
        plan = resolve_plan(args.project_uid, args.config_dir, run_uid=uids[0] if len(uids) == 1 else None,
                            run_uids=frozenset(uids), machine=machine)
    if Path(database).expanduser().resolve() != plan.database:
        raise ValueError("The project database changed. Reload the catalog before checking simulations.")
    return plan


def import_site_records(result, plan, pull, config_dir, *, preview):
    """Merge the site snapshot without scheduling another remote check."""
    replies = pull.registrations
    if (pull.error or not isinstance(replies, list) or not isinstance(pull.observations, dict)
            or len(replies) != len(pull.jobs)
            or not all(isinstance(r, dict) and isinstance(r.get("target_uid"), str)
                       and type(r.get("registered")) is bool for r in replies)
            or {r["target_uid"] for r in replies} != {j.target_uid for j in pull.jobs}):
        raise ValueError("Could not verify the site database response.")
    if replies:
        result["prepared_checked"] = len(replies)
        missing = sum(not reply["registered"] for reply in replies)
        if missing:
            result["prepared_missing"] = missing
            result["message"] += f" Missing {missing} site registration(s). Retry prepare-job."
        if not preview:
            save_preparation_checks(plan.database, plan.project_uid, pull.jobs, replies)

    if not pull.observations:
        return
    project = site_project_plan(plan.project_uid, plan.machine, config_dir)
    if project.database != plan.database:
        raise ValueError("The project database changed during the site check.")
    if project.host != plan.host:
        return
    for part in map(automatic_plan, project.parts()):
        evidence = []
        for group in site_cases(part):
            for uid, identity in group:
                row = pull.observations.get(uid)
                if (uid in pull.covered or not isinstance(row, list) or len(row) != 2
                        or not isinstance(row[1], dict)):
                    continue
                expected = json.dumps(identity)
                if row[0] == expected or _site_promoted_id(row[0], expected, uid, SITES[plan.machine], row[1]):
                    evidence.append(dict(row[1], _site_uid=uid))
        if not evidence:
            continue
        checked = preview_status_sync(part, evidence)
        if not checked["preview"]:
            continue
        if preview:
            count = checked["recordable"]
            result["recordable"] = result.get("recordable", 0) + count
            if checked["changes"]:
                result["state"] = "ready"
        else:
            checked = apply_status_sync(part, checked["preview"], config_dir=config_dir)
            count = checked["recorded"]
            result["recorded"] = result.get("recorded", 0) + count
            result["applied"] = result.get("applied", 0) + checked["applied"]
            if count and plan.run_uid is None:
                result["state"] = "applied"
        result.setdefault("changes", []).extend(checked["changes"])
        result["database_imported"] = result.get("database_imported", 0) + count
    if count := result.get("database_imported"):
        verb = "Available" if preview else "Imported"
        result["message"] += f" {verb} from the site database: {count} other observation(s)."


@dataclass
class Selection:
    args: argparse.Namespace
    plan: StatusSyncPlan
    parts: tuple[StatusSyncPlan, ...]
    pull: SitePull | None
    phase: str

    def requests(self):
        return [(part, self.pull, part is self.parts[-1]) for part in self.parts]


def prepare_selection(args, plan):
    phase = args.action if args.action in {"preview", "reconcile", "sync"} else "refresh"
    if phase != "refresh" and plan.machine not in SITES:
        raise ValueError("The two-step status workflow requires a supported HPC site.")
    pull = site_pull(plan) if phase != "reconcile" else None
    parts = plan.parts()
    if args.action == "poll":
        parts = tuple(p for p in map(automatic_plan, parts) if p.pools or p.pbs_jobs or p.folders)
    if not parts and pull and pull.jobs:
        plan = replace(plan, host=pull.jobs[0].host)
        parts = (replace(plan, source="prepared", skipped=0, pools=(), folders=(), pbs_jobs=()),)
    if not parts and args.action in {"poll", "sync"}:
        return {"state": "unchanged", "source": args.source, "checked": 0, "skipped": plan.skipped,
                "message": "No eligible cases for this check."}
    if not parts:
        return unavailable(f"No unique registered simulation or pool case could be checked on {machine_name(plan.machine)}.",
                           source="selection", checked=0, skipped=plan.skipped)
    capture = (pull is not None and not plan.host and phase == "refresh"
               and not plan.recover and not getattr(args, "recover_folders", False) and parts[0].source != "prepared")
    due = False
    if capture and args.action == "poll":
        try:
            due = history_due(args.config_dir, plan.machine)
            if due and SITES[plan.machine] == "slurm":
                pull.cursor = history_cursor(args.config_dir, plan.machine)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            pull.history_error = True
    if capture and not pull.history_error:
        if due:
            pull.history_mode = "due"
        elif plan.machine == "polaris":
            pull.history_mode = "cached"
    if getattr(args, "recover_folders", False):
        parts = tuple(replace(part, recover=True) for part in parts)
    return Selection(args, plan, parts, pull, phase)


def finish_selection(selection, replies):
    args, plan, parts = selection.args, selection.plan, selection.parts
    pull, phase = selection.pull, selection.phase
    results = []
    for part, reply in zip(parts, replies):
        if part.source == "prepared":
            result = reply
            if "observations" in result:
                result = {"state": "current", "checked": 0, "skipped": 0,
                          "message": "Checked prepared jobs in the site database."}
        else:
            result = refresh(part, config_dir=args.config_dir, phase=phase, response=reply)
        results.append(result)
        if result["state"] == "connect_required":
            break
    source = "selection"
    if len(parts) == 1 and not plan.host:
        if ((plan.machine == "perlmutter" and parts[0].source in {"database", "folders"})
                or (plan.machine == "polaris" and parts[0].source == "polaris")):
            source = parts[0].source
    if len(results) == 1:
        result = results[0]
    else:
        result = {key: sum(item.get(key, 0) for item in results)
                  for key in ("recorded", "applied", "checked", "skipped", "unreadable_pools")}
        for key in ("reconciled", "discovered", "recordable", "unchanged"):
            if any(key in item for item in results):
                result[key] = sum(item.get(key, 0) for item in results)
        for key in ("changes", "reported_active"):
            result[key] = [row for item in results for row in item.get(key, [])]
        if info := next((item["tracking"] for item in results if item.get("tracking")), None):
            result["tracking"] = info
        result["state"] = "applied" if result["recorded"] else results[-1]["state"]
        if phase == "preview" and result.get("recordable"):
            result["state"] = "ready" if result["changes"] else "current"
        result["message"] = " ".join(dict.fromkeys(item["message"] for item in results))
    if plan.skipped and plan.source == "selection":
        result["skipped"] = result.get("skipped", 0) + plan.skipped
        result["message"] += f" Skipped {plan.skipped} without a unique remote source."
    if plan.machine == "polaris" and "skipped" in result:
        result["unverified"] = result["skipped"]
    if args.action in {"poll", "refresh"} or args.source in SITES:
        source = args.source
    if pull and pull.registrations is not None:
        try:
            import_site_records(result, plan, pull, args.config_dir, preview=phase == "preview")
        except (OSError, LookupError, ValueError, sqlite3.Error) as error:
            result["message"] += f" Site database sync incomplete. {error}"
            if not result.get("recorded"):
                result["state"] = "unavailable"
    if pull and pull.inventory is not None:
        try:
            if not isinstance(pull.inventory, dict) or pull.inventory.get("machine") != plan.machine:
                raise ValueError("Unexpected job history source.")
            save_history(args.config_dir, pull.inventory)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            pull.history_error = True
    if pull and pull.history_error:
        result["history_error"] = True
    return {**result, "source": source}


def process_selection(args, plan):
    selection = prepare_selection(args, plan)
    if isinstance(selection, dict):
        return selection
    return finish_selection(selection, _read_batch(selection.requests(), selection.phase))


def _dashboard_selection(config_dir, request):
    if (not isinstance(request, dict) or type(request.get("automatic")) is not bool
            or not isinstance(request.get("project_uid"), str) or not request["project_uid"]
            or request.get("source") not in DASHBOARD_SOURCES):
        raise ValueError("Invalid status check.")
    source = request["source"]
    args = argparse.Namespace(project_uid=request["project_uid"], config_dir=config_dir, source=source,
                              action="poll" if request["automatic"] else "refresh")
    if source == "selection":
        if not request["automatic"]:
            args.action = "refresh-selection"
        plan = selection_plan(args, request.get("selection"))
    elif source in STATUS_MACHINES and (source != "database" or request["automatic"]):
        plan = site_project_plan(args.project_uid, STATUS_MACHINES[source], config_dir)
    else:
        plan = resolve_plan(args.project_uid, config_dir, source=source)
        if not plan.pools and not plan.folders:
            plan = replace(plan, source="selection")
    return prepare_selection(args, plan)


def refresh_batch(config_dir, requests):
    """Keep the dashboard's order and isolate projects using different login accounts."""
    if not isinstance(requests, list):
        raise ValueError("Expected a list of project checks.")
    groups, results = {}, [None] * len(requests)
    for index, request in enumerate(requests):
        try:
            selection = _dashboard_selection(config_dir, request)
            if isinstance(selection, dict):
                results[index] = selection
                continue
            plan = selection.plan
            groups.setdefault((plan.machine, plan.host, SITES.get(plan.machine, plan.pbs)), []).append((index, selection))
        except (OSError, ValueError, LookupError, sqlite3.Error) as error:
            results[index] = unavailable(str(error))
    for group in groups.values():
        items = [item for _, selection in group for item in selection.requests()]
        replies = iter(_read_batch(items, "refresh"))
        for index, selection in group:
            subset = [next(replies) for _ in selection.parts]
            try:
                results[index] = finish_selection(selection, subset)
            except (OSError, ValueError, LookupError, sqlite3.Error) as error:
                results[index] = unavailable(str(error))
    return results


def run(args):
    source = args.source
    try:
        if getattr(args, "recover_folders", False) and not (
                args.action in {"refresh-run", "refresh-selection"}
                or source == "selection" and args.action in {"preview", "reconcile"}):
            raise ValueError("Folder recovery requires an explicit simulation selection.")
        if args.action == "refresh-batch":
            return refresh_batch(args.config_dir, json.load(sys.stdin))
        if args.action == "refresh-jobs":
            if __package__:
                from .scheduler_jobs import discover_jobs
            else:
                from scheduler_jobs import discover_jobs
            return refresh_jobs(args.config_dir, json.load(sys.stdin), discover_jobs)
        if args.action in TRACKING_ACTIONS:
            return run_tracking_action(args.action, args.config_dir, json.load(sys.stdin))
        if args.action in FOLDER_ACTIONS:
            payload = {} if args.action == "folder-list" else json.load(sys.stdin)
            return run_folder_action(args.action, args.config_dir, payload)
        if args.action == "agent-usage":
            try:
                codex = codex_usage(args.config_dir)
            except (OSError, ValueError, sqlite3.Error):
                codex = {"enabled": False, "message": "Could not read the private Codex usage file."}
            report = usage_report(args.config_dir, include_daily=True, since=codex.get("since"))
            return {**report, "codex": codex}
        if args.action == "set-codex-usage":
            payload = json.load(sys.stdin)
            if not isinstance(payload, dict) or set(payload) != {"enabled"} or type(payload["enabled"]) is not bool:
                raise ValueError("Invalid Codex usage preference.")
            codex_usage(args.config_dir, enable=payload["enabled"])
            return {"state": "applied", "message": "Local Codex counter preference saved."}
        if args.action == "set-agent-usage":
            payload = json.load(sys.stdin)
            if not isinstance(payload, dict) or set(payload) != {"enabled"}:
                raise ValueError("Invalid usage preference.")
            set_usage_enabled(args.config_dir, payload["enabled"])
            return {"state": "applied", "message": "DLite token counting preference saved."}
        if args.action == "review":
            payload = json.load(sys.stdin)
            keys = ("database_path", "version", "decision", "note")
            if not isinstance(payload, dict) or not all(isinstance(payload.get(key), str) for key in keys):
                raise ValueError("Invalid simulation review request.")
            options = {key: payload[key] for key in keys}
            run_uid = payload.get("run_uid")
            pool_uid = payload.get("pool_uid")
            if isinstance(pool_uid, str) and pool_uid and run_uid is None:
                count = save_pool_review(args.project_uid, pool_uid, **options, config_dir=args.config_dir)
                return {"state": "applied", "message": f"Dismissed {count} simulations.", "recorded": count}
            if not isinstance(run_uid, str) or not run_uid or pool_uid is not None:
                raise ValueError("Select a simulation or a pool to review.")
            save_run_review(args.project_uid, run_uid, **options, config_dir=args.config_dir)
            return {"state": "applied", "message": "Simulation review saved."}
        if args.action in {"refresh-run", "refresh-selection"} or (
                source == "selection" and args.action in {"preview", "reconcile", "sync"}):
            return process_selection(args, selection_plan(args, json.load(sys.stdin)))
        if (source in SITES and args.action in {"refresh", "poll", "preview", "reconcile", "sync"}
                or source == "database" and args.action == "poll"):
            machine = STATUS_MACHINES.get(source, source)
            return process_selection(args, site_project_plan(args.project_uid, machine, args.config_dir))
        if args.action in {"preview", "reconcile", "sync"}:
            raise ValueError("Choose a supported HPC site or --source selection.")
        if source == "selection":
            raise ValueError("A simulation selection is required.")
        if args.action == "connection":
            return connection_status(source if source in HOSTS else STATUS_MACHINES["database"])
        if args.action in {"check", "refresh", "poll"}:
            plan = resolve_plan(args.project_uid, args.config_dir, source=source)
            if args.action == "refresh" and source in {"database", "folders"}:
                if not plan.pools and not plan.folders:
                    plan = replace(plan, source="selection")
                return process_selection(args, plan)
            if args.action == "poll":
                plan = automatic_plan(plan)
                if not (plan.pools or plan.folders or plan.pbs_jobs):
                    return {"state": "unchanged", "source": source, "checked": 0,
                            "message": "No eligible cases for this check."}
            if source == "folders" and not plan.folders:
                return unavailable(
                    "No eligible Perlmutter simulations have a uniquely identifiable directory or pool case.",
                    source=source, checked=0, unverified=plan.skipped,
                )
            if source == "database" and not plan.pools:
                return unavailable(
                    "No Perlmutter pool cases have both a registered remote source and a unique case identity.",
                    source=source, skipped=plan.skipped,
                )
            if source == "polaris" and not plan.pbs_jobs:
                return unavailable(
                    "No eligible Polaris runs have a unique recorded PBS job ID.",
                    source=source, checked=0, unverified=plan.skipped,
                )
            result = check(plan) if args.action == "check" else refresh(plan, config_dir=args.config_dir)
            return {**result, "source": source}

        try:
            payload = json.load(sys.stdin)
            if not isinstance(payload, dict):
                raise ValueError("Expected an object")
            preview = payload.get("preview", payload)
            if not isinstance(preview, dict):
                raise ValueError("Missing preview")
        except ValueError:
            return unavailable("Check the project again to get a new preview.")
        source = preview.get("source", "database")
        if source not in STATUS_SOURCES:
            return unavailable("Check the project again to get a new preview.")
        plan = resolve_plan(args.project_uid, args.config_dir, source=source)
        return apply_status_sync(plan, preview, config_dir=args.config_dir)
    except (OSError, ValueError, LookupError, sqlite3.Error) as error:
        return unavailable(str(error), source=source)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-uid", "--campaign-uid")
    parser.add_argument("--config-dir", type=Path)
    global_actions = ("refresh-jobs", "refresh-batch", *TRACKING_ACTIONS, *FOLDER_ACTIONS, "connection", "agent-usage",
                      "set-agent-usage", "set-codex-usage")
    parser.add_argument("action", choices=(*global_actions, "check", "preview", "reconcile", "sync",
                                           "refresh", "refresh-run", "refresh-selection", "poll", "apply", "review"))
    parser.add_argument("--source", choices=tuple(dict.fromkeys((*DASHBOARD_SOURCES, *SITES))), default="database")
    parser.add_argument("--recover-folders", action="store_true",
                        help="Allow log and output folder recovery for explicitly selected simulations only.")
    args = parser.parse_args()
    if args.action not in global_actions and not args.project_uid:
        parser.error("--project-uid is required for status checks and updates")
    print(json.dumps(run(args)))


if __name__ == "__main__":
    main()
