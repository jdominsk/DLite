"""Check registered HPC projects and save verified run statuses."""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from dlite.adapters.codex_usage import codex_usage
from dlite.core.agent_usage import set_usage_enabled, usage_report

if __package__:
    from .snapshot import machine_name
    from .remote_quota import CONNECT_OPTIONS, HOSTS, SSH_OPTIONS, connection_error, connection_options, connection_status
    from .run_review import save_pool_review, save_run_review
    from .status_sync_apply import apply_status_sync, preview_status_sync
    from .status_sync_plan import STATUS_SOURCES, poll_eligible, resolve_plan
else:
    from snapshot import machine_name
    from remote_quota import CONNECT_OPTIONS, HOSTS, SSH_OPTIONS, connection_error, connection_options, connection_status
    from run_review import save_pool_review, save_run_review
    from status_sync_apply import apply_status_sync, preview_status_sync
    from status_sync_plan import STATUS_SOURCES, poll_eligible, resolve_plan


SMALL_POOL_BYTES = 8 * 1024 * 1024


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
            pools.append(replace(pool, cases=cases))
    return replace(plan, pools=tuple(pools),
                   folders=tuple(c for c in plan.folders if eligible(c) and (c.logs or c.job_id)),
                   pbs_jobs=tuple(c for c in plan.pbs_jobs if eligible(c)))


def read_remote(plan):
    """Fetch read-only, scoped observations before applying transition rules."""
    pbs_jobs = plan.source in {"polaris", "pbs"}
    folders = plan.source == "folders"
    machine = plan.machine
    label = machine_name(machine)
    host = plan.host or HOSTS.get(machine, machine)
    # Only the standard library is needed. Prefer the user's login Python,
    # with the existing GX installation as a fallback for older login nodes.
    command = "exec /usr/bin/python3 -B -" if pbs_jobs else (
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
            {"path": pool.path, "marker_uid": pool.marker_uid, "project_uid": plan.project_uid,
             **({"max_extra_db_bytes": SMALL_POOL_BYTES, "required_count": pool.required_count}
                if plan.run_uids is not None else {}),
             "cases": [{"case_id": case.case_id, "run_dir": case.run_dir, "input_path": case.input_path}
                       for case in pool.cases]}
            for pool in plan.pools
        ]
    reader = Path(__file__).with_name(reader_name).read_text(encoding="utf-8")
    options = ""
    if folders and plan.run_uids is not None:
        options = ", scoped=True"
    if plan.pools and plan.pbs:
        reader += "\ncollect_pool_status = collect_status\n"
        reader += Path(__file__).with_name("status_sync_polaris.py").read_text(encoding="utf-8")
        collector, options = "collect_pool_status", ", pbs_reader=collect_status"
    payload = repr(json.dumps(targets, ensure_ascii=True))
    program = f"{reader}\n\nimport json\nprint(json.dumps({collector}(json.loads({payload}){options})))\n"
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
        if pbs_jobs:
            return unavailable(f"{label} status sync needs /usr/bin/python3 on the login node.")
        return unavailable(f"{label} status checks need Python 3.9 or newer with SQLite on the login node.")
    if result.returncode != 0:
        target = "registered PBS jobs" if pbs_jobs else "simulation folders" if folders else "registered pools"
        return unavailable(f"The {label} login node could not check the {target}.")
    try:
        response = json.loads(result.stdout)
        observations = response["observations"]
        checked = response["checked"]
        skipped = response["skipped"]
        reported = response.get("reported_active", []) if plan.source == "database" else []
        unreadable = response["unreadable_pools"] if plan.source == "database" else 0
        pool_counts = response.get("pool_counts", [checked] if len(plan.pools) == 1 else [])
        if (
            not isinstance(observations, list) or any(not isinstance(row, dict) for row in observations)
            or any(type(count) is not int or count < 0 for count in (checked, skipped, unreadable))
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
    except (KeyError, TypeError, ValueError):
        return unavailable(f"{label} returned an unreadable run status response.")
    return {"observations": observations, "checked": checked, "skipped": skipped,
            "reported_active": reported, "unreadable_pools": unreadable, "pool_counts": pool_counts}


def check(plan):
    response = read_remote(plan)
    if "observations" not in response:
        return response
    observations, reported = response["observations"], response["reported_active"]
    checked, skipped, unreadable = response["checked"], response["skipped"], response["unreadable_pools"]
    if plan.run_uids is not None and plan.pools:
        # Each selected database has its own time and size budget.
        plan = replace(plan, pools=tuple(replace(pool, cases=pool.cases[:n])
                                        for pool, n in zip(plan.pools, response["pool_counts"])))
    preview = preview_status_sync(plan, observations, checked=checked, skipped=skipped, reported_active=reported)
    if unreadable:
        preview["unreadable_pools"] = unreadable
        preview["message"] += f" Could not read {unreadable} recorded pool database(s)."
    if plan.source in {"polaris", "pbs"} and skipped:
        preview["pbs_unresolved"] = skipped
        preview["message"] += " PBS could not verify some recorded job IDs."
    return preview


def refresh(plan, *, config_dir=None):
    """Save the verified observations from one check, rechecking local row versions."""
    result = check(plan)
    preview = result.pop("preview", None)
    if preview is None:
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
        others = saved["recorded"] - int(selected is not None)
        if others:
            noun = "simulation" if others == 1 else "simulations"
            message += f" · Refreshed {others} other {noun} in the same pool."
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
    if (not isinstance(uids, list) or not uids
            or not all(isinstance(uid, str) and uid.strip() for uid in uids)
            or not isinstance(database, str) or not database.strip()
            or ((not single or machine is not None) and (not isinstance(machine, str) or not machine))):
        raise ValueError("Select simulations from the current project catalog.")
    plan = resolve_plan(args.project_uid, args.config_dir, run_uid=uids[0] if len(uids) == 1 else None,
                        run_uids=frozenset(uids), machine=machine)
    if Path(database).expanduser().resolve() != plan.database:
        raise ValueError("The project database changed. Reload the catalog before checking simulations.")
    parts = plan.parts()
    if not parts:
        return unavailable(f"No unique pool case, job ID or recorded log could be checked on {machine_name(plan.machine)}.",
                           source="selection", checked=0, skipped=plan.skipped)
    results = []
    for part in parts:
        result = refresh(part, config_dir=args.config_dir)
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
        for key in ("changes", "reported_active"):
            result[key] = [row for item in results for row in item.get(key, [])]
        result["state"] = "applied" if result["recorded"] else results[-1]["state"]
        result["message"] = " ".join(dict.fromkeys(item["message"] for item in results))
    if plan.skipped:
        result["skipped"] = result.get("skipped", 0) + plan.skipped
        result["message"] += f" Skipped {plan.skipped} without a unique remote source."
    return {**result, "source": source}


def run(args):
    source = args.source
    try:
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
        if args.action in {"refresh-run", "refresh-selection"}:
            return refresh_selection(args, json.load(sys.stdin))
        if source == "selection":
            raise ValueError("A simulation selection is required.")
        if args.action == "connection":
            return connection_status("polaris" if source == "polaris" else "perlmutter")
        if args.action in {"check", "refresh", "poll"}:
            plan = resolve_plan(args.project_uid, args.config_dir, source=source)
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
    parser.add_argument("action", choices=(*global_actions, "check", "refresh", "refresh-run", "refresh-selection", "poll", "apply", "review"))
    parser.add_argument("--source", choices=(*STATUS_SOURCES, "selection"), default="database")
    args = parser.parse_args()
    if args.action not in global_actions and not args.project_uid:
        parser.error("--project-uid is required for status checks and updates")
    print(json.dumps(run(args)))


if __name__ == "__main__":
    main()
