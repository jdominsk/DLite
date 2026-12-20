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
from dlite.core.run_evidence import object_json, run_presentation

if __package__:
    from .remote_quota import CONNECT_OPTIONS, HOSTS, SSH_OPTIONS, connection_error, connection_options, connection_status
    from .run_review import save_pool_review, save_run_review
    from .status_sync_apply import apply_status_sync, preview_status_sync
    from .status_sync_plan import STATUS_SOURCES, resolve_plan
else:
    from remote_quota import CONNECT_OPTIONS, HOSTS, SSH_OPTIONS, connection_error, connection_options, connection_status
    from run_review import save_pool_review, save_run_review
    from status_sync_apply import apply_status_sync, preview_status_sync
    from status_sync_plan import STATUS_SOURCES, resolve_plan


def unavailable(message, **details):
    return {"state": "unavailable", "message": message, **details}


def automatic_plan(plan):
    """Filter after resolving identities so a hidden duplicate stays ambiguous."""
    def eligible(case):
        state, decision = run_presentation(case.status, object_json(case.metadata_json))
        status = case.status.strip().casefold()
        return not decision and (
            state in {"running", "pending"} or status == "prepared"
            or (plan.source == "database" and status == "interrupted")
        )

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
    polaris = plan.source == "polaris"
    folders = plan.source == "folders"
    machine = "polaris" if polaris else "perlmutter"
    label = "Polaris" if polaris else "Perlmutter"
    host = HOSTS[machine]
    # Only the standard library is needed. Prefer the user's login Python,
    # with the existing GX installation as a fallback for older login nodes.
    command = "exec /usr/bin/python3 -B -" if polaris else (
        'for py in python3 python3.13 python3.12 python3.11 python3.10 python3.9 '
        '"$HOME/.conda/envs/gxenv/bin/python"; do '
        '"$py" -IB -c "import sqlite3,sys; sys.exit(sys.version_info < (3, 9))" 2>/dev/null '
        '&& exec "$py" -IB -; done; exit 127'
    )
    if polaris:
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
             "cases": [{"case_id": case.case_id, "run_dir": case.run_dir, "input_path": case.input_path}
                       for case in pool.cases]}
            for pool in plan.pools
        ]
    reader = Path(__file__).with_name(reader_name).read_text(encoding="utf-8")
    payload = repr(json.dumps(targets, ensure_ascii=True))
    program = f"{reader}\n\nimport json\nprint(json.dumps({collector}(json.loads({payload}))))\n"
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
            connection_message = f"Connect to {label} in Terminal and retry."
            if not polaris:
                connection_message += " Renew your NERSC SSH certificate with sshproxy if needed."
            return {
                "state": state, "message": connection_message,
                "ssh_host": host, "connect_args": [*CONNECT_OPTIONS, host],
            }
        return unavailable(message)
    if result.returncode in {126, 127}:
        if polaris:
            return unavailable("Polaris status sync needs /usr/bin/python3 on the login node.")
        return unavailable("Perlmutter status checks need Python 3.9 or newer with SQLite on the login node.")
    if result.returncode != 0:
        target = "registered PBS jobs" if polaris else "simulation folders" if folders else "registered pools"
        return unavailable(f"The {label} login node could not check the {target}.")
    try:
        response = json.loads(result.stdout)
        observations = response["observations"]
        checked = response["checked"]
        skipped = response["skipped"]
        reported = response.get("reported_active", []) if plan.source == "database" else []
        unreadable = response["unreadable_pools"] if plan.source == "database" else 0
        if (
            not isinstance(observations, list) or any(not isinstance(row, dict) for row in observations)
            or any(type(count) is not int or count < 0 for count in (checked, skipped, unreadable))
            or not isinstance(reported, list) or len(reported) > skipped
            or any(not isinstance(row, dict) for row in reported)
            or checked != len(observations) + skipped
            or ((folders or polaris) and checked != len(targets))
        ):
            raise ValueError("Invalid remote response")
    except (KeyError, TypeError, ValueError):
        return unavailable(f"{label} returned an unreadable run status response.")
    return {"observations": observations, "checked": checked, "skipped": skipped,
            "reported_active": reported, "unreadable_pools": unreadable}


def check(plan):
    response = read_remote(plan)
    if "observations" not in response:
        return response
    observations, reported = response["observations"], response["reported_active"]
    checked, skipped, unreadable = response["checked"], response["skipped"], response["unreadable_pools"]
    preview = preview_status_sync(plan, observations, checked=checked, skipped=skipped, reported_active=reported)
    if unreadable:
        preview["unreadable_pools"] = unreadable
        preview["message"] += f" Could not read {unreadable} recorded pool database(s)."
    if plan.source == "polaris" and skipped:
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
    return {
        **result, **saved, "message": message, "skipped": skipped,
        **({"unverified": skipped} if plan.source != "database" else {}),
    }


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
    parser.add_argument("action", choices=(*global_actions, "check", "refresh", "poll", "apply", "review"))
    parser.add_argument("--source", choices=STATUS_SOURCES, default="database")
    args = parser.parse_args()
    if args.action not in global_actions and not args.project_uid:
        parser.error("--project-uid is required for status checks and updates")
    print(json.dumps(run(args)))


if __name__ == "__main__":
    main()
