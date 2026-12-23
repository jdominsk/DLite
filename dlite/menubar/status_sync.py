"""Check registered HPC projects and save verified run statuses."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from dlite.adapters.codex_usage import codex_usage
from dlite.core.agent_usage import set_usage_enabled, usage_report
from dlite.core.job_preparation import PreparedJob, registered_preparations, save_preparation_checks
from dlite.core.repository import ReadOnlyRepository
from dlite.tools.dlite_submit import SCHEMA as SUBMISSION_SCHEMA

if __package__:
    from .snapshot import machine_name
    from .remote_quota import CONNECT_OPTIONS, HOSTS, SSH_OPTIONS, connection_error, connection_options, connection_status
    from .run_review import save_pool_review, save_run_review
    from .status_sync_apply import apply_status_sync, preview_status_sync
    from .status_sync_plan import (STATUS_SOURCES, StatusSyncPlan, polaris_project_plan, poll_eligible,
                                   registered_project, resolve_plan)
else:
    from snapshot import machine_name
    from remote_quota import CONNECT_OPTIONS, HOSTS, SSH_OPTIONS, connection_error, connection_options, connection_status
    from run_review import save_pool_review, save_run_review
    from status_sync_apply import apply_status_sync, preview_status_sync
    from status_sync_plan import (STATUS_SOURCES, StatusSyncPlan, polaris_project_plan, poll_eligible,
                                  registered_project, resolve_plan)


@dataclass
class SitePull:
    """One DB-only operation per project and site, independent of simulation filters."""
    jobs: tuple[PreparedJob, ...]
    covered: frozenset[str]
    registrations: list[dict] | None = None
    observations: dict | None = None
    error: bool = False


def site_pull(plan):
    if plan.machine not in HOSTS:
        return None
    with ReadOnlyRepository(plan.database) as repo:
        jobs = tuple(job for job in registered_preparations(repo, plan.project_uid) if job.machine == plan.machine)
    if not jobs and plan.machine != "polaris":
        return None
    covered = frozenset(uid for part in plan.parts() for group in site_cases(part) for uid, _ in group)
    return SitePull(jobs, covered)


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
                   folders=tuple(c for c in plan.folders if eligible(c) and (c.logs or c.job_id or plan.run_uids)),
                   pbs_jobs=tuple(c for c in plan.pbs_jobs if eligible(c)))


def submission_targets(plan):
    """Supply only identities from the selected machine and registered project."""
    if plan.machine not in {"aurora", "polaris", "perlmutter"}:
        return []
    if plan.pools:
        return [{"target_uid": pool.pool_uid, "target_kind": "pool",
                 "root": str(Path(pool.path).parent), "pool_path": pool.path}
                for pool in plan.pools if pool.pool_uid]
    return [{"target_uid": case.uid, "target_kind": "simulation",
             "root": case.run_dir, "job_id": case.job_id}
            for case in plan.pbs_jobs or plan.folders if case.run_dir and case.case_id is None]


def site_cases(plan):
    """Bind each site observation to the same catalog identity on both passes."""
    if plan.pools:
        return [[(case.uid, ("pool", pool.pool_uid, str(Path(pool.path).parent), pool.path,
                              case.case_id, case.run_dir, case.input_path, None))
                 for case in pool.cases] for pool in plan.pools]
    return [[(case.uid, ("simulation", case.uid, case.run_dir, None, case.case_id,
                         case.run_dir, None, case.job_id)) for case in plan.pbs_jobs or plan.folders]]


def read_remote(plan, *, phase="preview", pull=None):
    """Preview, reconcile, or read verified site records for one source."""
    if phase not in {"preview", "refresh", "reconcile", "sync"}:
        raise ValueError("Unknown remote monitoring phase.")
    pbs_jobs = plan.source in {"polaris", "pbs"}
    folders = plan.source == "folders"
    machine = plan.machine
    label = machine_name(machine)
    host = plan.host or HOSTS.get(machine, machine)
    # Only the standard library is needed. Prefer the user's login Python,
    # with the existing GX installation as a fallback for older login nodes.
    command = (
        'for py in python3 python3.13 python3.12 python3.11 python3.10 python3.9 '
        '"$HOME/.conda/envs/gxenv/bin/python"; do '
        '"$py" -IB -c "import sqlite3,sys; sys.exit(sys.version_info < (3, 9))" 2>/dev/null '
        '&& exec "$py" -IB -; done; exit 127'
    )
    if pbs_jobs:
        reader_name, collector = "status_sync_polaris.py", "collect_status"
        targets = [case.job_id for case in plan.pbs_jobs]
    elif folders:
        reader_name, collector = "status_sync_folders.py", "collect_folder_status"
        targets = [
            {"run_dir": case.run_dir, "case_id": case.case_id, "status": case.status, "updated_at": case.updated_at,
             "logs": case.logs, "job_id": case.job_id, "kind": case.kind,
             "started_at": case.started_at, "stdout_log": case.stdout_log, "stderr_log": case.stderr_log}
            for case in plan.folders
        ]
    else:
        reader_name, collector = "status_sync_remote.py", "collect_status"
        targets = [
            {"path": pool.path, "marker_uid": pool.marker_uid, "project_uid": plan.project_uid, "machine": machine,
             **({"recover": True, "required_count": pool.required_count} if plan.recover else {}),
             "cases": [{"case_id": case.case_id, "run_dir": case.run_dir, "input_path": case.input_path}
                       for case in pool.cases]}
            for pool in plan.pools
        ]
    reader = Path(__file__).with_name(reader_name).read_text(encoding="utf-8")
    options = ""
    if folders:
        options = f", scoped={plan.run_uids is not None}, recover={plan.recover}"
    if plan.pools and plan.pbs:
        reader += "\ncollect_pool_status = collect_status\n"
        reader += Path(__file__).with_name("status_sync_polaris.py").read_text(encoding="utf-8")
        collector, options = "collect_pool_status", ", pbs_reader=collect_status"
    payload = repr(json.dumps(targets, ensure_ascii=True))
    scope = submission_targets(plan)
    if machine == "polaris":
        # Only unique standalone directories qualify for scheduler discovery.
        standalone = {c.uid: c.updated_at for c in plan.folders if c.standalone and not c.job_id}
        if folders:
            scope = [target for target in scope if target["target_uid"] in standalone]
        for target in scope:
            if target["target_uid"] in standalone:
                target.update(discover=True, updated_at=standalone[target["target_uid"]])
    setup = ""
    if scope:
        scheduler = "pbs" if machine in {"aurora", "polaris"} else "slurm"
        if scheduler == "pbs" and folders:
            reader += "\n" + Path(__file__).with_name("status_sync_polaris.py").read_text(encoding="utf-8")
        reader += "\n" + Path(__file__).with_name("status_sync_submissions.py").read_text(encoding="utf-8")
        setup = (f"scope = {scope!r}\n"
                 f"receipts = lookup_submissions({machine!r}, {scheduler!r}, {plan.project_uid!r}, scope)\n")
        if scheduler == "pbs":
            setup += (f"collect_status = shared_pbs_reader(collect_status, receipts, "
                      f"history={pbs_jobs or machine == 'polaris'})\n")
    request = f"{collector}(json.loads({payload}){options})"
    if scope:
        lookup = "collect_status" if scheduler == "pbs" else ("_read_queue" if folders else "active_job_states")
        request = (f"attach_submissions({request}, receipts, {scheduler!r}, scope, {lookup}, "
                   f"discover={machine == 'polaris'})")
    if machine == "polaris":
        store = Path(__file__).with_name("status_sync_store.py").read_text(encoding="utf-8")
        if not scope:
            reader += "\n" + Path(__file__).with_name("status_sync_submissions.py").read_text(encoding="utf-8")
            setup = "scope = []\nreceipts = {}\n"
        reader += "\n" + store
        if phase == "sync":
            # An independent pull never invokes a scheduler or a worker reader.
            setup = ""
            request = f"pull_site({plan.project_uid!r}, {site_cases(plan)!r})"
        else:
            reserved = sorted(plan.reserved_jobs) if folders and scope else []
            request = (f"reconcile_polaris({plan.project_uid!r}, {site_cases(plan)!r}, scope, receipts, "
                       f"{request}, {SUBMISSION_SCHEMA!r}, {phase!r}, {reserved!r})")
    if plan.source == "prepared":
        reader = setup = ""
        request = "dict(observations=[], checked=0, skipped=0)"
    program = f"{reader}\n\nimport json\n{setup}result = {request}\n"
    if pull is not None:
        if plan.source == "prepared" and machine == "polaris":
            program += Path(__file__).with_name("status_sync_store.py").read_text(encoding="utf-8") + "\n"
        program += Path(__file__).with_name("status_sync_prepared.py").read_text(encoding="utf-8") + "\n"
        targets_db = [job.target() for job in pull.jobs]
        program += ("try:\n"
                    f"    result['registrations'] = read_preparations({machine!r}, {plan.project_uid!r}, {targets_db!r})\n")
        if machine == "polaris":
            program += (f"    result['cached'] = project_observations({machine!r}, {plan.project_uid!r}, "
                        f"{pull.covered!r})\n")
        program += "except (OSError, ValueError, sqlite3.Error):\n    result['pull_error'] = True\n"
    program += "print(json.dumps(result))\n"
    ssh_options = [option for option in SSH_OPTIONS if option != "-n"]
    # Reuse the quota connection and stream the helper to the login node.
    try:
        result = subprocess.run(
            ["/usr/bin/ssh", *ssh_options, *connection_options(host), host, command],
            input=program, capture_output=True, text=True, errors="replace", timeout=35,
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
        target = "registered PBS jobs" if pbs_jobs else "simulation folders" if folders else "registered pools"
        return unavailable(f"The {label} login node could not check the {target}.")
    try:
        response = json.loads(result.stdout)
        if not isinstance(response, dict):
            raise ValueError("Invalid remote response")
        if response.get("site_error"):
            return unavailable(f"Polaris operations.sqlite could not {response['site_error']}. No local changes saved.")
        observations = response["observations"]
        checked = response["checked"]
        skipped = response["skipped"]
        reported = response.get("reported_active", []) if plan.source == "database" else []
        unreadable = response["unreadable_pools"] if plan.source == "database" else 0
        counts = {key: response[key] for key in ("reconciled", "discovered") if key in response}
        pool_counts = response.get("pool_counts", [checked] if len(plan.pools) == 1 else [])
        if (
            not isinstance(observations, list) or any(not isinstance(row, dict) for row in observations)
            or any(type(count) is not int or count < 0 for count in (checked, skipped, unreadable, *counts.values()))
            or not isinstance(reported, list) or len(reported) > skipped
            or any(not isinstance(row, dict) for row in reported)
            or checked != len(observations) + skipped
            or ((folders or pbs_jobs) and checked != len(targets))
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
    except (KeyError, TypeError, ValueError):
        return unavailable(f"{label} returned an unreadable run status response.")
    return {"observations": observations, "checked": checked, "skipped": skipped,
            "reported_active": reported, "unreadable_pools": unreadable, "pool_counts": pool_counts, **counts}


def check(plan, *, phase="preview", pull=None):
    response = read_remote(plan, phase=phase, pull=pull)
    if "observations" not in response:
        return response
    observations, reported = response["observations"], response["reported_active"]
    checked, skipped, unreadable = response["checked"], response["skipped"], response["unreadable_pools"]
    preview = preview_status_sync(plan, observations, checked=checked, skipped=skipped, reported_active=reported)
    preview.update({key: response[key] for key in ("reconciled", "discovered") if key in response})
    if unreadable:
        preview["unreadable_pools"] = unreadable
        preview["message"] += f" Could not read {unreadable} recorded pool database(s)."
    if plan.source in {"polaris", "pbs"} and skipped:
        preview["pbs_unresolved"] = skipped
        preview["message"] += " PBS could not verify some recorded job IDs."
    return preview


def refresh(plan, *, config_dir=None, phase="refresh", pull=None):
    """Save the verified observations from one check, rechecking local row versions."""
    if phase == "reconcile":
        remote = read_remote(plan, phase=phase)
        if "reconciled" not in remote:
            return remote if "observations" not in remote else unavailable("Missing remote reconciliation result.")
        return {"state": "reconciled", "message": "Reconciled remote observations on Polaris.",
                "checked": remote["checked"], "skipped": remote["checked"] - remote["reconciled"],
                "discovered": remote["discovered"], "reconciled": remote["reconciled"]}
    result = check(plan, phase=phase, pull=pull)
    preview = result.pop("preview", None)
    if phase == "preview" or preview is None:
        return result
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


def refresh_selection(args, payload):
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
        if machine not in HOSTS or args.action == "reconcile" or getattr(args, "recover_folders", False):
            raise ValueError("Select a supported site for prepared jobs.")
        _, catalog = registered_project(args.project_uid, args.config_dir)
        plan = StatusSyncPlan(args.project_uid, catalog, (), 0, "selection", machine=machine)
    else:
        plan = resolve_plan(args.project_uid, args.config_dir, run_uid=uids[0] if len(uids) == 1 else None,
                            run_uids=frozenset(uids), machine=machine)
    if Path(database).expanduser().resolve() != plan.database:
        raise ValueError("The project database changed. Reload the catalog before checking simulations.")
    return process_selection(args, plan)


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

    # Polaris also keeps per-worker observations. A site receipt alone is
    # never proof that a particular member of a pool ran.
    if plan.machine != "polaris" or not pull.observations:
        return
    project = polaris_project_plan(plan.project_uid, config_dir)
    if project.database != plan.database:
        raise ValueError("The project database changed during the site check.")
    for part in map(automatic_plan, project.parts()):
        evidence = []
        for group in site_cases(part):
            for uid, identity in group:
                row = pull.observations.get(uid)
                if (uid not in pull.covered and isinstance(row, list) and len(row) == 2
                        and row[0] == json.dumps(identity) and isinstance(row[1], dict)):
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


def process_selection(args, plan):
    """Check linked databases and include one site-wide database read per project."""
    phase = args.action if args.action in {"preview", "reconcile", "sync"} else "refresh"
    if phase != "refresh" and plan.machine != "polaris":
        raise ValueError("The two-step status workflow requires a Polaris selection.")
    pull = site_pull(plan) if phase != "reconcile" else None
    parts = plan.parts()
    if args.action == "poll":
        parts = tuple(p for p in map(automatic_plan, parts) if p.pools or p.pbs_jobs or p.folders)
    if not parts and pull and pull.jobs:
        parts = (replace(plan, source="prepared", skipped=0, pools=(), folders=(), pbs_jobs=()),)
    if not parts and args.action == "poll":
        return {"state": "unchanged", "source": args.source, "checked": 0, "skipped": plan.skipped,
                "message": "No eligible cases for this check."}
    if not parts:
        return unavailable(f"No unique pool case, job ID or recorded log could be checked on {machine_name(plan.machine)}.",
                           source="selection", checked=0, skipped=plan.skipped)
    results = []
    for part in parts:
        batch = pull if part is parts[-1] else None
        if part.source == "prepared":
            result = read_remote(part, phase=phase, pull=batch)
            if "observations" in result:
                result = {"state": "current", "checked": 0, "skipped": 0,
                          "message": "Checked prepared jobs in the site database."}
        else:
            if getattr(args, "recover_folders", False):
                part = replace(part, recover=True)
            result = refresh(part, config_dir=args.config_dir, phase=phase, pull=batch)
        results.append(result)
        if result["state"] == "connect_required" or "checked" not in result:
            # Retrying another reader on this same host would repeat a failed login.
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
        for key in ("reconciled", "discovered", "recordable"):
            if any(key in item for item in results):
                result[key] = sum(item.get(key, 0) for item in results)
        for key in ("changes", "reported_active"):
            result[key] = [row for item in results for row in item.get(key, [])]
        result["state"] = "applied" if result["recorded"] else results[-1]["state"]
        if phase == "preview" and result.get("recordable"):
            result["state"] = "ready" if result["changes"] else "current"
        result["message"] = " ".join(dict.fromkeys(item["message"] for item in results))
    if plan.skipped and plan.source == "selection":
        result["skipped"] = result.get("skipped", 0) + plan.skipped
        result["message"] += f" Skipped {plan.skipped} without a unique remote source."
    if plan.machine == "polaris" and "skipped" in result:
        result["unverified"] = result["skipped"]
    if args.action in {"poll", "refresh"} or args.source in {"polaris", "aurora"}:
        source = args.source
    if pull and pull.registrations is not None:
        try:
            import_site_records(result, plan, pull, args.config_dir, preview=phase == "preview")
        except (OSError, LookupError, ValueError, sqlite3.Error) as error:
            result["message"] += f" Site database sync incomplete. {error}"
            if not result.get("recorded"):
                result["state"] = "unavailable"
    return {**result, "source": source}


def run(args):
    source = args.source
    try:
        if getattr(args, "recover_folders", False) and not (
                args.action in {"refresh-run", "refresh-selection"}
                or source == "selection" and args.action in {"preview", "reconcile"}):
            raise ValueError("Folder recovery requires an explicit simulation selection.")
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
            return refresh_selection(args, json.load(sys.stdin))
        if source == "polaris" and args.action in {"preview", "reconcile", "sync", "refresh", "poll"}:
            return process_selection(args, polaris_project_plan(args.project_uid, args.config_dir))
        if source == "aurora" and args.action in {"refresh", "poll"}:
            _, database = registered_project(args.project_uid, args.config_dir)
            return process_selection(args, StatusSyncPlan(args.project_uid, database, (), 0, "selection",
                                                          machine="aurora"))
        if args.action in {"preview", "reconcile", "sync"}:
            raise ValueError("Choose --source polaris or --source selection.")
        if source == "selection":
            raise ValueError("A simulation selection is required.")
        if args.action == "connection":
            return connection_status(source if source in HOSTS else "perlmutter")
        if args.action in {"check", "refresh", "poll"}:
            plan = resolve_plan(args.project_uid, args.config_dir, source=source)
            if (source == "database" and args.action in {"refresh", "poll"}
                    or source == "folders" and args.action == "refresh"):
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
    global_actions = ("connection", "agent-usage", "set-agent-usage", "set-codex-usage")
    parser.add_argument("action", choices=(*global_actions, "check", "preview", "reconcile", "sync",
                                           "refresh", "refresh-run", "refresh-selection", "poll", "apply", "review"))
    parser.add_argument("--source", choices=(*STATUS_SOURCES, "selection", "aurora"), default="database")
    parser.add_argument("--recover-folders", action="store_true",
                        help="Allow log and output folder recovery for explicitly selected simulations only.")
    args = parser.parse_args()
    if args.action not in global_actions and not args.project_uid:
        parser.error("--project-uid is required for status checks and updates")
    print(json.dumps(run(args)))


if __name__ == "__main__":
    main()
