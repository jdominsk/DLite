"""Read-only Datamak Lite snapshot for the macOS menu bar."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import posixpath
import re
import sqlite3
import stat
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from dlite.core.repository import LiteRepository, ReadOnlyRepository
from dlite.core.user_config import load_user_index, read_profile_identity


RUN_TYPES = {"run", "simulation", "simulation_segment"}
POOL_TYPES = {"pool", "simulation_pool"}
CATALOG_CATEGORIES = {
    "figure": "Figures", "analysis": "Analyses", "analysis_run": "Analyses",
    "analysis_pool": "Analyses", "diagnostic_run": "Analyses",
    "presentation": "Slides & presentations", "slides": "Slides & presentations", "slide": "Slides & presentations",
    "paper": "Papers & documents", "manuscript": "Papers & documents", "document": "Papers & documents",
    "archived_email": "Emails", "email": "Emails",
    "input": "Inputs", "gx_input": "Inputs", "equilibrium": "Inputs", "geometry_file": "Inputs", "profile": "Inputs",
    "dataset": "Datasets & restarts", "history_file": "Datasets & restarts", "restart_file": "Datasets & restarts",
    "simulation_history_directory": "Datasets & restarts", "gx_step_history_collection": "Datasets & restarts",
    "step_history_dataset": "Datasets & restarts", "gx_r_step_history": "Datasets & restarts",
    "pool": "Pools", "simulation_pool": "Pools",
    "development_component": "Code development",
    "development_change": "Code development",
    "development_verification": "Code development",
}
RESULT_CATEGORIES = {"Figures", "Analyses", "Slides & presentations", "Papers & documents"}
MACHINE_NAMES = {"perlmutter": "Perlmutter", "polaris": "Polaris", "aurora": "Aurora", "frontier": "Frontier"}
RUN_STATES = {
    "running": {"running", "running_from_pbs", "r"},
    "pending": {"pending", "queued", "queued_from_pbs", "submitted", "submitted_pending",
                "torun", "restart", "wait", "waiting", "pd", "q"},
    "completed": {"success", "complete", "completed", "finished", "converged", "done"},
    "attention": {"error", "failed", "crashed", "interrupted", "stopped_walltime_limit",
                  "crashed_partial_output", "timeout", "cancelled", "canceled", "hold",
                  "started_then_stopped_before_f3d", "walltime_stopped_medium_debug_variant",
                  "walltime_stopped_xgca_outputs_present", "restart_available_output_missing"},
}
CRASHED_STATUSES = {"crashed", "crashed_partial_output"}
FAILED_STATUSES = CRASHED_STATUSES | {"failed", "error"}
QUEUED_STATUSES = {"queued", "queued_from_pbs", "submitted", "submitted_pending", "pd", "q"}
STATUS_DISPOSITIONS = {
    "accepted_failure": "accepted_failure", "failure_accepted": "accepted_failure",
    "put_aside": "put_aside", "set_aside": "put_aside",
}
NO_REMOTE_DIRECTORY = {"alias_symlink", "no_run_directory"}
FOLLOW_UP_AFTER = timedelta(days=1)
STATUS_SYNC_OBSERVATION = "remote_status_sync"
SIMULATION_FILE_LIMIT = 8
TIB = 1024**4
GX_ARCHIVE_ROOT = "/pscratch/sd/j/jdominsk/GX"
GX_FINGERPRINT_METHOD = "recursive_path_size_mtime_ns_symlink_sha256_v1"


def object_json(value: str) -> dict[str, Any]:
    try:
        payload = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def record(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def utc_stamp(value: Any, *, sqlite: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        if not sqlite:
            return None
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def latest(values: list[str | None]) -> str | None:
    return max((value for value in values if value), default=None)


def run_state(status: str) -> str:
    normalized = status.strip().lower()
    return next((state for state, keys in RUN_STATES.items() if normalized in keys), "other")


def run_presentation(status: str, metadata: dict[str, Any]) -> tuple[str, str | None]:
    """Group explicit review decisions separately from operational status."""
    state = run_state(status)
    value = metadata.get("status_disposition", status)
    if not isinstance(value, str):
        return state, None
    disposition = STATUS_DISPOSITIONS.get(re.sub(r"[\s_-]+", "_", value.strip().casefold()))
    review = record(metadata.get("status_review"))
    active = has_recorded_activity(status, metadata)
    if review and "status_disposition" in metadata:
        reviewed_at = utc_stamp(review.get("reviewed_at"))
        observed_at = observation(metadata, status=status)
        if (review.get("status") != status or review.get("job_id") != recorded_job_id(metadata, status)
                or not reviewed_at or (active and observed_at and observed_at >= reviewed_at)):
            return state, None
    elif active:
        return state, None
    return ("completed", disposition) if disposition else (state, None)


def project_state(counts: Counter[str]) -> str:
    if counts["completed"] and counts["completed"] == sum(counts.values()):
        return "completed"
    return next((key for key in ("running", "pending", "attention") if counts[key]), "idle")


def observation(metadata: dict[str, Any], *, status: str | None = None) -> str | None:
    dates = [metadata.get(key) for key in (
        "checked_at", "last_status_check_utc", "last_progress_check_utc", "status_observed_at",
        "status_observed_at_utc", "last_observed_at", "last_seen_at",
    )]
    last_check = record(metadata.get("last_status_check"))
    scheduler = record(metadata.get("scheduler"))
    dates.extend([last_check.get("observed_at_utc"), scheduler.get("checked_at")])
    status_sync = record(metadata.get(STATUS_SYNC_OBSERVATION))
    if status is not None and status_sync.get("local_status") == status:
        dates.append(status_sync.get("observed_at"))
    return latest([utc_stamp(value) for value in dates])


def has_recorded_activity(status: str, metadata: dict[str, Any]) -> bool:
    scheduler = record(metadata.get(STATUS_SYNC_OBSERVATION))
    return (run_state(status) == "running" or status.strip().casefold() in QUEUED_STATUSES
            or (run_state(status) == "pending" and scheduler.get("local_status") == status
                and scheduler.get("job_state") in ("PENDING", "Q", "W")))


def stale_activity(
    row: sqlite3.Row, metadata: dict[str, Any], now: datetime, *, jobs: bool = False,
) -> bool:
    status = row["status"]
    observed = observation(metadata, status=status)
    return bool((entity_location(row, metadata)[0] or observed or jobs)
                and has_recorded_activity(status, metadata)
                and (observed is None or datetime.fromisoformat(observed.replace("Z", "+00:00")) < now - FOLLOW_UP_AFTER))


def review_version(row: sqlite3.Row) -> str:
    fields = [row[key] for key in ("id", "type", "path", "status", "updated_at", "metadata_json")]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def machine_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    host = value.rsplit("@", 1)[-1].strip().lower().split(".", 1)[0]
    return host if host in MACHINE_NAMES else None


def remote_location(path: Any, metadata: dict[str, Any]) -> tuple[str | None, str | None]:
    """Recognize explicitly recorded remote paths and NERSC's distinctive roots."""
    host = next(
        (machine for key in ("machine", "remote_host", "host", "source_host")
         if (machine := machine_id(metadata.get(key)))),
        None,
    )
    if not isinstance(path, str):
        return host, None
    if path.startswith("ssh://"):
        try:
            url = urlsplit(path)
            host = machine_id(url.hostname) or host
            path = unquote(url.path)
        except ValueError:
            return host, None
    elif match := re.fullmatch(r"([^/]+):(/.*)", path):
        host = machine_id(match[1]) or host
        path = match[2]
    if path.startswith(("/pscratch/", "/global/")):
        host = host or "perlmutter"
    if not host or not path.startswith("/") or path.startswith(("/Users/", "/private/", "/tmp/")):
        return host, None
    return host, posixpath.normpath(path)


def entity_location(row: sqlite3.Row, metadata: dict[str, Any]) -> tuple[str | None, str | None]:
    return remote_location(metadata.get("remote_path") or metadata.get("remote_root") or row["path"], metadata)


def recorded_simulation_kind(metadata: dict[str, Any]) -> str | None:
    category = metadata.get("category")
    if isinstance(category, str):
        category = category.strip().casefold()
        if category == "gx-r-replay" or category.startswith("gx-r-replay-"):
            return "GX-R"
        if re.match(r"(?:normal-gx|mygx|gx)-trac(?:e|er)(?:-|$)", category):
            return "Tracer"
    labels = {"gx": "GX", "gx-r": "GX-R", "gxr": "GX-R", "tracer": "Tracer",
              "agik": "AGIK", "xgc": "XGC", "xgc1": "XGC1", "xgca": "XGCa"}
    for key in ("code", "code_family"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return labels.get(value.strip().casefold(), value.strip())
    variant = metadata.get("variant")
    return labels.get(variant.strip().casefold()) if isinstance(variant, str) else None


def simulation_summary(
    row: sqlite3.Row, kind: str | None, metadata: dict[str, Any], now: datetime,
) -> dict[str, Any]:
    state, disposition = run_presentation(row["status"], metadata)
    stale = state in ("running", "pending") and stale_activity(row, metadata, now)
    review = record(metadata.get("status_review"))
    return {"uid": row["uid"], "name": row["name"], "kind": kind,
            "status": row["status"], "state": state, "disposition": disposition,
            "stale_activity": stale, "review_version": review_version(row),
            "can_reopen": disposition is not None and "status_disposition" in metadata,
            "can_dismiss": state != "completed" and (stale or not has_recorded_activity(row["status"], metadata)),
            "review_note": review.get("note") if disposition and isinstance(review.get("note"), str) else None}


def linked_pool_runs(
    repo: LiteRepository, runs: list[sqlite3.Row], pool_ids: set[int],
) -> dict[int, list[sqlite3.Row]]:
    members = defaultdict(list)
    if pool_ids:
        for run in runs:
            for relation in repo.outgoing_relations(run["id"]):
                pool_id = relation["target_entity_id"]
                if relation["relation_type"] == "member_of" and pool_id in pool_ids:
                    members[pool_id].append(run)
    return members


def pool_review_version(members: list[dict[str, Any]]) -> str:
    versions = sorted((run["uid"], run["review_version"], run["can_dismiss"]) for run in members)
    return hashlib.sha256(json.dumps(versions).encode()).hexdigest()


def pool_goal(row: sqlite3.Row, metadata: dict[str, Any]) -> str | None:
    for field in ("scan_goal", "scan_motivation", "goal", "motivation", "purpose"):
        value = metadata.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return row["description"].strip() or None


def simulation_order(simulation: dict[str, Any]) -> tuple[int, str, str]:
    order = {"running": 0, "pending": 1, "attention": 2, "completed": 3, "other": 4}
    return order[simulation["state"]], simulation["name"].casefold(), simulation["uid"]


def recorded_job_id(metadata: dict[str, Any], status: str) -> str | None:
    scheduler = record(metadata.get("scheduler"))
    remote = record(metadata.get(STATUS_SYNC_OBSERVATION))
    values = (
        remote.get("job_id") if remote.get("local_status") == status else None,
        scheduler.get("current_job_id"), metadata.get("slurm_job_id"), metadata.get("pbs_job_id"),
        metadata.get("job_id"), scheduler.get("job_id"), scheduler.get("last_job_id"),
        metadata.get("last_slurm_job_id"),
    )
    for value in values:
        if type(value) is int and value > 0:
            return str(value)
        if isinstance(value, str) and value.strip().casefold() not in {"", "0", "none", "unknown", "null", "-"}:
            return value.strip()
    return None


def recorded_simulation_files(repo: ReadOnlyRepository, row_id: int) -> tuple[list[dict[str, str]], int]:
    files = []
    for artifact in repo.artifacts_for_entity(row_id):
        kind, path = artifact["kind"], artifact["path"]
        if not path or kind.startswith("planned_") or kind.endswith(("_directory", "_root")):
            continue
        info = object_json(artifact["metadata_json"])
        if info.get("planned") is True:
            continue
        remote_observed = info.get("remote_exists") is True or (
            info.get("remote_exists") is not False
            and any(nonnegative_bytes(info.get(key)) is not None for key in ("stat_bytes", "remote_size_bytes"))
        )
        if artifact["exists_on_disk"] == 1 or remote_observed:
            files.append({"id": str(artifact["id"]), "kind": kind, "path": path})
    return files[:SIMULATION_FILE_LIMIT], len(files)


def simulation_details(
    repo: ReadOnlyRepository, row: sqlite3.Row, metadata: dict[str, Any],
) -> dict[str, Any]:
    machine, run_path = entity_location(row, metadata)
    if not run_path:
        recorded_path = metadata.get("remote_path") or metadata.get("remote_root") or row["path"]
        if isinstance(recorded_path, str) and recorded_path.strip():
            run_path = recorded_path.strip()
    scientific_status = row["scientific_status"].strip()
    if scientific_status.casefold() in {"", "candidate", "unknown", "not_evaluated"}:
        scientific_status = None
    files, file_count = recorded_simulation_files(repo, row["id"])
    updated_at = utc_stamp(row["updated_at"], sqlite=True)
    remote_status = record(metadata.get(STATUS_SYNC_OBSERVATION))
    return {
        "machine": MACHINE_NAMES.get(machine),
        "run_path": run_path,
        "updated_at": updated_at,
        "touched_at": latest([updated_at, utc_stamp(row["created_at"], sqlite=True),
                              utc_stamp(remote_status.get("status_at"), sqlite=True)]),
        "observed_at": observation(metadata, status=row["status"]),
        "job_id": recorded_job_id(metadata, row["status"]),
        "scientific_status": scientific_status,
        "files": files,
        "file_count": file_count,
    }


def email_sent_at(metadata: dict[str, Any]) -> str | None:
    recorded = metadata.get("sent_at_as_recorded")
    sent = utc_stamp(metadata.get("sent_at")) or utc_stamp(recorded)
    if sent is not None or not isinstance(recorded, str):
        return sent
    try:
        return utc_stamp(parsedate_to_datetime(recorded).isoformat())
    except ValueError:
        return None


def catalog_objects(
    repo: ReadOnlyRepository,
    rows: dict[int, sqlite3.Row],
    metadata: dict[int, dict[str, Any]],
) -> tuple[dict[int, dict], dict[int, set[int]]]:
    excluded = RUN_TYPES | {repo.project_entity_type}
    objects = {}
    for row_id, row in rows.items():
        if row["type"] in excluded:
            continue
        category = CATALOG_CATEGORIES.get(row["type"], "Other records")
        info = metadata[row_id]
        sent = email_sent_at(info) if category == "Emails" else None
        item = {
            "uid": row["uid"], "name": row["name"], "kind": row["type"], "category": category,
            "status": row["status"], "path": row["path"], "files": [],
            "recorded_at": sent or utc_stamp(info.get("recorded_at")) or utc_stamp(row["created_at"], sqlite=True),
        }
        objects[row_id] = item
    for file in repo.conn.execute("SELECT id, entity_id, kind, path FROM artifact ORDER BY id"):
        item = objects.get(file["entity_id"])
        if item is not None and file["path"] and not file["kind"].startswith("planned_"):
            item["files"].append({"id": str(file["id"]), "kind": file["kind"], "path": file["path"]})

    consumers = defaultdict(set)
    for link in repo.conn.execute("SELECT source_entity_id, relation_type, target_entity_id FROM relation"):
        source, relation, target = link
        if source not in rows or target not in rows:
            continue
        if relation in {"produces", "used_by", "has_slide"}:
            consumers[source].add(target)
        elif relation in {"analyzes", "derived_from", "documents", "plots", "produced_by", "produced_from",
                          "uses_analysis", "uses_dataset", "uses_figure", "uses_history", "uses_input", "uses_output"}:
            consumers[target].add(source)
    return objects, consumers


def related_results(
    run_id: int, objects: dict[int, dict], consumers: dict[int, set[int]], visible: set[str],
) -> list[str]:
    """Follow explicit downstream provenance without walking through other simulations or pools."""
    pending = list(consumers.get(run_id, ()))
    seen = {run_id}
    results = []
    while pending:
        target = pending.pop()
        if target in seen:
            continue
        seen.add(target)
        item = objects.get(target)
        if item is None or item["uid"] not in visible:
            continue
        if item["category"] in RESULT_CATEGORIES:
            results.append(item)
        if item["category"] in RESULT_CATEGORIES | {"Datasets & restarts"}:
            pending.extend(consumers.get(target, ()))
    return [item["uid"] for item in sorted(results, key=lambda item: (item["name"].casefold(), item["uid"]))]


def project_details(
    entry: dict[str, Any],
    rows: list[sqlite3.Row],
    metadata: dict[int, dict[str, Any]],
    now: datetime,
    repo: ReadOnlyRepository,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    runs = [row for row in rows if row["type"] in RUN_TYPES]
    catalog_types = RUN_TYPES | {repo.project_entity_type}
    pools = [row for row in rows if row["type"] in POOL_TYPES]
    pool_kinds = {row["id"]: recorded_simulation_kind(metadata[row["id"]]) for row in pools}
    members_by_pool = linked_pool_runs(repo, runs, set(pool_kinds))
    member_kinds = defaultdict(set)
    for pool_id, members in members_by_pool.items():
        if pool_kinds[pool_id]:
            for member in members:
                member_kinds[member["id"]].add(pool_kinds[pool_id])
    simulations = []
    for row in runs:
        kind = recorded_simulation_kind(metadata[row["id"]])
        if kind is None and len(member_kinds[row["id"]]) == 1:
            kind = next(iter(member_kinds[row["id"]]))
        simulations.append(simulation_summary(row, kind, metadata[row["id"]], now))
    by_uid = {simulation["uid"]: simulation for simulation in simulations}
    def pool_machines(pool: sqlite3.Row) -> list[str]:
        machine, _ = entity_location(pool, metadata[pool["id"]])
        if machine:
            return [MACHINE_NAMES[machine]]
        return sorted({
            MACHINE_NAMES[host]
            for member in members_by_pool.get(pool["id"], [])
            if (host := entity_location(member, metadata[member["id"]])[0])
        })

    groups = []
    for pool in pools:
        members = [by_uid[row["uid"]] for row in members_by_pool.get(pool["id"], [])]
        if members:
            failures = Counter(run["status"].strip().casefold() for run in members
                               if run["state"] == "attention" and run["disposition"] is None)
            groups.append({"uid": pool["uid"], "name": pool["name"],
                           "goal": pool_goal(pool, metadata[pool["id"]]),
                           "machines": pool_machines(pool),
                           "member_uids": [run["uid"] for run in sorted(members, key=simulation_order)],
                           "crashed_count": sum(failures[status] for status in CRASHED_STATUSES),
                           "failed_count": sum(failures[status] for status in FAILED_STATUSES),
                           "review_version": pool_review_version(members)})
    individual_kinds = {simulation["kind"] for simulation in simulations}
    pool_only_kinds = {"GX-R", "Tracer"} - individual_kinds
    simulation_pools = [
        {**simulation_summary(row, pool_kinds[row["id"]], metadata[row["id"]], now),
         "pool_goal": pool_goal(row, metadata[row["id"]]),
         "machines": pool_machines(row),
         "updated_at": utc_stamp(row["updated_at"], sqlite=True)}
        for row in pools if pool_kinds[row["id"]] in pool_only_kinds and row["id"] not in members_by_pool
    ]

    counted = runs
    kind = "runs"
    if not counted:
        counted = [row for row in rows if row["type"] == "job"]
        kind = "jobs"
    if not counted:
        counted = pools
        kind = "pools"

    presentations = {row["id"]: run_presentation(row["status"], metadata[row["id"]]) for row in counted}
    counts = Counter(state for state, _ in presentations.values())
    dismissed = sum(disposition is not None for _, disposition in presentations.values())
    machines = sorted({
        MACHINE_NAMES[machine] for row in rows if row["type"] in RUN_TYPES | POOL_TYPES | {"job"}
        if (machine := entity_location(row, metadata[row["id"]])[0])
    })
    state = project_state(counts)
    stale, active_dates, dates = 0, [], []
    for row in counted:
        info = metadata[row["id"]]
        observed_at = observation(info, status=row["status"])
        dates.append(observed_at)
        if presentations[row["id"]][0] in ("running", "pending") and has_recorded_activity(row["status"], info):
            active_dates.append(observed_at)
            stale += int(stale_activity(row, info, now, jobs=kind == "jobs"))

    alert = None
    if stale:
        noun = {"runs": "run", "jobs": "job", "pools": "pool"}[kind]
        label = f"{stale} {noun}s" if stale != 1 else f"1 {noun}"
        verb = "have" if stale != 1 else "has"
        alert = {
            "id": f"{entry['uid']}:check-status",
            "title": "Check recorded activity",
            "detail": f"{label} recorded as running or queued {verb} no observation in the last 24 hours.",
            "project_uid": entry["uid"],
        }
    result = {
        **entry,
        **{key: counts[key] if counted else None for key in RUN_STATES},
        "successful": counts["completed"] - dismissed, "dismissed": dismissed, "stale": stale,
        "simulations": sorted(simulations, key=simulation_order),
        "pool_groups": sorted(groups, key=lambda group: (group["name"].casefold(), group["uid"])),
        "simulation_pools": sorted(simulation_pools, key=simulation_order),
        "catalog_uids": [row["uid"] for row in rows if row["type"] not in catalog_types],
        "machines": machines,
        "updated_at": latest([utc_stamp(row["updated_at"], sqlite=True) for row in rows]),
        "checked_at": latest(active_dates or dates),
        "state": state,
        "count_kind": kind if counted else None,
        "message": alert["detail"] if alert else None,
    }
    return result, alert


def nonnegative_bytes(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return int(value) if value >= 0 and value == int(value) else None


def storage_item(
    machine: str, kind: str, title: str, path: str,
    *, size: int | None = None, observed_at: str | None = None,
    archive_path: str | None = None, note: str | None = None,
    archive_state: str | None = None, archive_detail: str | None = None,
    archive_plan_eligible: bool = False, archive_source_kind: str | None = None,
) -> tuple[str, dict[str, Any]]:
    item = {
        "id": f"{kind}:{path}",
        "name": title,
        "kind": kind,
        "path": path,
        "size_bytes": size,
        "observed_at": observed_at,
        "archive_path": archive_path,
        "note": note,
    }
    if kind == "remote":
        item.update(
            archive_state=archive_state or "unarchived",
            archive_detail=archive_detail or "No archive is recorded for this run.",
            archive_plan_eligible=archive_plan_eligible,
        )
    if archive_source_kind is not None:
        item["archive_source_kind"] = archive_source_kind
    return machine, item


def directory_fingerprint(metadata: dict[str, Any]) -> str | None:
    fingerprint = metadata.get("directory_fingerprint")
    if (metadata.get("fingerprint_method") == GX_FINGERPRINT_METHOD
            and isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint)):
        return fingerprint
    return None


def full_directory_revision(archive: dict[str, Any], archive_type: str) -> bool:
    return (
        archive_type == "hpss_archive_revision"
        and archive.get("archive_policy") == "directory_snapshot"
        and archive.get("verification_level") == "FULL_INVENTORY"
    )


def run_archive_evidence(
    row: sqlite3.Row,
    source: dict[str, Any],
    relation: dict[str, Any],
    archive: dict[str, Any],
    artifact: dict[str, Any],
    archive_type: str,
) -> tuple[int, str, str]:
    machine, path = entity_location(row, source)
    recorded_paths = {
        remote_location(value, {"machine": archive.get("source_host") or machine})
        for value in (archive.get("source_path"), archive.get("source_resolved_path"),
                      relation.get("source_path"), artifact.get("source_path"))
        if value
    }
    if not machine or not path or (machine, path) not in recorded_paths:
        return 0, "review", "A linked archive exists, but its source directory match is unverified."
    if archive.get("source_entity_uid") and archive["source_entity_uid"] != row["uid"]:
        return 0, "review", "The archive revision identifies a different source entity."

    fingerprint = directory_fingerprint(archive)
    verified_at = utc_stamp(archive.get("verification_completed_at_utc"))
    if not full_directory_revision(archive, archive_type):
        if archive.get("exclude_restart_files"):
            return 1, "review", "The historical archive excluded restart files by policy."
        return 1, "review", "An archive is recorded. Full directory verification is unavailable."

    # A source observation uses the planner inventory fields for this exact path.
    inventory = record(source.get("latest_source_inventory"))
    observed_at = utc_stamp(inventory.get("observed_at_utc"))
    current_fingerprint = directory_fingerprint(inventory)
    observed_path = remote_location(inventory.get("source_path"), {"machine": machine})
    if fingerprint and current_fingerprint and verified_at and observed_at and observed_path == (machine, path):
        if current_fingerprint == fingerprint and observed_at >= verified_at:
            return 4, "archived", "The verified archive matches the last recorded source inventory."
        if current_fingerprint != fingerprint and observed_at > verified_at:
            return 3, "review", "The recorded source inventory changed after this archive was verified."
    return 2, "review", "A full archive was verified. The latest source inventory has not been matched."


def gx_archive_plan_eligible(
    machine: str, path: str, metadata: dict[str, Any], has_gx_input: bool
) -> bool:
    code = metadata.get("code") or metadata.get("code_family")
    is_gx = code.lower() in {"gx", "gx-r", "gxr"} if isinstance(code, str) else has_gx_input
    return machine == "perlmutter" and path.startswith(GX_ARCHIVE_ROOT + "/") and is_gx


# Keep every candidate until the selected project is known. A shared run
# can have a different best visible archive in each project.
ArchiveCandidates = dict[int, list[tuple[tuple[int, str], str, dict[str, str]]]]


def best_archive(candidates: ArchiveCandidates, row_id: int, visible: set[str] | None = None) -> dict[str, str]:
    if row_id not in candidates:
        return {}
    choices = (item for item in candidates[row_id] if visible is None or item[1] in visible)
    best = max(choices, key=lambda item: item[0], default=None)
    return best[2] if best else {}


def archived_sources(
    repo: ReadOnlyRepository, rows: dict[int, sqlite3.Row], metadata: dict[int, dict[str, Any]],
) -> tuple[list[tuple[str, dict[str, Any]]], ArchiveCandidates]:
    records = []
    candidates: ArchiveCandidates = defaultdict(list)
    archive_artifacts = {
        (item["entity_id"], item["path"]): object_json(item["metadata_json"])
        for item in repo.conn.execute(
            "SELECT entity_id, path, metadata_json FROM artifact WHERE kind='hpss_archive_directory'"
        )
        if item["entity_id"] in rows
    }
    links = repo.conn.execute(
        """
        SELECT r.source_entity_id, r.metadata_json, a.uid AS archive_uid, a.path AS archive_path,
               a.type AS archive_type, a.metadata_json AS archive_metadata
        FROM relation r
        JOIN entity a ON a.id=r.target_entity_id
        WHERE r.relation_type='archived_in'
          AND a.type IN ('hpss_archive_collection', 'hpss_archive_revision')
          AND lower(a.status) IN ('available', 'complete', 'completed', 'verified')
        ORDER BY a.id
        """
    )
    for link in links:
        row = rows.get(link["source_entity_id"])
        if row is None or row["type"] not in RUN_TYPES | POOL_TYPES | {"collection", "simulation_history_directory"}:
            continue
        relation = object_json(link["metadata_json"])
        archive = object_json(link["archive_metadata"])
        machine, path = entity_location(row, {**archive, **metadata[row["id"]], **relation})
        archive_path = relation.get("hpss_path") or link["archive_path"]
        if not machine or not path or not isinstance(archive_path, str):
            continue
        archived_at = latest([utc_stamp(value) for value in (
            relation.get("archive_recorded_at_utc"), archive.get("archive_recorded_at_utc"),
            archive.get("verification_completed_at_utc"),
        )])
        note = "Restart files excluded" if archive.get("exclude_restart_files") else "Archive recorded"
        source_kind = row["type"]
        if source_kind in RUN_TYPES:
            source_kind = "simulation"
        elif source_kind in POOL_TYPES:
            source_kind = "pool"
        size = None
        if full_directory_revision(archive, link["archive_type"]) and utc_stamp(archive.get("verification_completed_at_utc")):
            size = nonnegative_bytes(archive.get("source_total_bytes"))
            if size is not None and size >= 2**63:
                size = None
        records.append(storage_item(
            machine, "archive", row["name"], path, archive_path=archive_path,
            observed_at=archived_at, note=note, archive_source_kind=source_kind, size=size,
        ))
        if row["type"] in RUN_TYPES:
            artifact = archive_artifacts.get((row["id"], archive_path), {})
            rank, state, detail = run_archive_evidence(
                row, metadata[row["id"]], relation, archive, artifact, link["archive_type"],
            )
            priority = (rank, archived_at or "")
            candidates[row["id"]].append((priority, link["archive_uid"], {
                "archive_state": state, "archive_detail": detail, "archive_path": archive_path,
            }))
    return records, candidates


def measured_directories(
    repo: ReadOnlyRepository, rows: dict[int, sqlite3.Row], metadata: dict[int, dict[str, Any]],
) -> list[tuple[str, dict[str, Any]]]:
    records = []
    metrics = repo.conn.execute(
        """
        SELECT entity_id, name, value, context_json FROM metric
        WHERE name IN ('storage_allocated_bytes', 'whole_pool_allocated_bytes')
          AND unit IN ('byte', 'bytes')
        """
    )
    for metric in metrics:
        row = rows.get(metric["entity_id"])
        context = object_json(metric["context_json"])
        size = nonnegative_bytes(metric["value"])
        if row is None or size is None:
            continue
        machine, path = remote_location(
            context.get("observed_path") or context.get("source_root"), metadata[row["id"]],
        )
        if not machine or not path:
            continue
        records.append(storage_item(
            machine, "disk", row["name"] if metric["name"] == "storage_allocated_bytes"
            else posixpath.basename(path), path, size=size,
            observed_at=utc_stamp(context.get("observed_at_utc")), note="Observed allocated bytes",
        ))
    return records


def quota_observations(
    repo: ReadOnlyRepository,
) -> list[tuple[str, dict[str, Any]]]:
    """Read machine-wide audits that may sit outside registered projects."""
    records = []
    summaries = repo.conn.execute(
        """
        SELECT a.path, e.metadata_json
        FROM artifact a JOIN entity e ON e.id=a.entity_id
        WHERE a.kind='storage_audit_final_summary' AND a.format='json'
          AND e.type='storage_audit' AND lower(e.status) IN ('complete', 'completed')
        """
    )
    for summary in summaries:
        file = Path(summary["path"])
        try:
            if not file.is_absolute() or not file.is_file() or file.stat().st_size > 1024**2:
                continue
            report = object_json(file.read_text())
        except (OSError, UnicodeError):
            continue
        info = object_json(summary["metadata_json"])
        machine, path = remote_location(report.get("root"), info)
        if machine != "perlmutter" or not path or path != info.get("scratch_root") or not path.startswith("/pscratch/"):
            continue
        if not (observed_at := utc_stamp(report.get("observed_at_utc"))):
            continue
        used_tib = report.get("quota_reported_used_tib")
        used = None
        if isinstance(used_tib, (int, float)) and not isinstance(used_tib, bool):
            used_bytes = used_tib * TIB
            if isinstance(used_bytes, int) or math.isfinite(used_bytes):
                used = nonnegative_bytes(round(used_bytes))
        records.append((machine, {
            "known_bytes": nonnegative_bytes(report.get("allocated_bytes")),
            "quota_limit_bytes": nonnegative_bytes(report.get("quota_bytes")),
            "quota_used_bytes": used,
            "storage_scope": "SCRATCH",
            "updated_at": observed_at,
        }))
    return records


def measured_archive_usage(items: list[dict[str, Any]]) -> tuple[int | None, int]:
    sized = sorted(
        ((item["archive_path"].rstrip("/"), item["size_bytes"]) for item in items
         if item["kind"] == "archive" and item["archive_path"] and item["size_bytes"] is not None),
        key=lambda entry: (len(entry[0]), entry[0], -entry[1]),
    )
    included: dict[str, int] = {}
    for path, size in sized:
        if not any(path == parent or path.startswith(parent + "/") for parent in included):
            included[path] = size
    total = sum(included.values())
    return total if included and total < 2**63 else None, len(included)


def machine_summary(
    seen_machines: set[str],
    storage: list[tuple[str, dict[str, Any]]],
    quotas: list[tuple[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    machines = {}
    for machine in seen_machines | {host for host, _ in storage + quotas}:
        entries = {}
        for host, item in storage:
            if host != machine:
                continue
            item_id = item["id"]
            previous = entries.get(item_id)
            if not previous or (previous["observed_at"] or "") < (item["observed_at"] or ""):
                entries[item_id] = item
        items = sorted(entries.values(), key=lambda item: (item["kind"], item["name"].casefold(), item["id"]))
        counts = Counter(item["kind"] for item in items)
        archive_bytes, measured_archives = measured_archive_usage(items)
        defaults = dict.fromkeys(("known_bytes", "quota_used_bytes", "quota_limit_bytes", "updated_at", "storage_scope"))
        latest_quota = max((quota for host, quota in quotas if host == machine),
                           key=lambda quota: quota["updated_at"], default={})
        machines[machine] = {
            "id": machine, "name": MACHINE_NAMES[machine], "remote_runs": counts["remote"],
            "archived_runs": counts["archive"], "measured_runs": counts["disk"], "storage": items,
            "known_archive_bytes": archive_bytes, "measured_archives": measured_archives,
            **defaults, **latest_quota,
        }
    return sorted(machines.values(), key=lambda item: item["name"])


def database_file_bytes(path: Path | None) -> int | None:
    """Measure a SQLite database and its current companion files."""
    if path is None:
        return None
    try:
        database = path.stat()
        if not stat.S_ISREG(database.st_mode):
            return None
        size = database.st_size
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                companion = path.with_name(path.name + suffix).stat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(companion.st_mode):
                size += companion.st_size
        return size
    except (OSError, ValueError):
        return None


def local_snapshot(now: datetime, config_dir: Path | None) -> dict[str, Any]:
    snapshot = {
        "generated_at": utc_stamp(now.isoformat()), "mode": "local",
        "projects": [], "machines": [], "alerts": [], "hpc_status": "unchecked", "database_bytes": None,
    }
    alerts = snapshot["alerts"]
    try:
        registry = load_user_index(config_dir)["projects"]
    except (OSError, ValueError) as error:
        alerts.append({"id": "registry", "title": "Project registry unavailable", "detail": str(error)})
        return snapshot

    entries = {}
    duplicates = set()
    unregistered = 0
    for entry in registry:
        if not isinstance(entry, dict) or not isinstance(entry.get("uid"), str) or not entry["uid"].strip():
            unregistered += 1
            continue
        if entry["uid"] in entries:
            duplicates.add(entry["uid"])
            continue
        entries[entry["uid"]] = {
            "uid": entry["uid"], "name": str(entry.get("name") or entry["uid"]),
            "profile_path": entry.get("profile") if isinstance(entry.get("profile"), str) else None,
            "database_path": entry.get("database") if isinstance(entry.get("database"), str) else None,
            "is_datamak_database": entry.get("project_type") == "datamak_database",
            "is_treasurer": entry.get("activity_kind") == "treasurer",
            "is_private": entry.get("visibility") == "private",
        }
    if unregistered:
        alerts.append({
            "id": "registry-entries", "title": "Incomplete project registry",
            "detail": f"{unregistered} registry entries have no project identifier.",
        })
    if not entries and not unregistered:
        alerts.append({
            "id": "registry-empty", "title": "No registered projects",
            "detail": "DLite uses the project registry to find local project databases.",
        })

    by_database: dict[Path | None, list[dict[str, Any]]] = {}
    for entry in entries.values():
        database = entry["database_path"]
        path = Path(database).expanduser() if database else None
        if path and not path.is_absolute():
            profile = entry["profile_path"]
            path = (Path(profile).expanduser().parent / path).absolute() if profile else None
        try:
            resolved = path.resolve() if path is not None else None
        except (OSError, RuntimeError, ValueError):
            resolved = path
        by_database.setdefault(resolved, []).append({**entry, "database_path": str(path) if path else database})

    projects, storage, quotas = [], [], []
    seen_machines = set()
    database_sizes = []
    for path, registered in by_database.items():
        database_bytes = database_file_bytes(path)
        if database_bytes is not None:
            database_sizes.append(database_bytes)
        for entry in registered:
            entry.update(database_bytes=database_bytes, database_shared=path is not None and len(registered) > 1)
            if path is not None:
                entry["database_key"] = str(path)
        remaining = registered.copy()
        try:
            if path is None or not path.is_file():
                raise FileNotFoundError(path)
            with ReadOnlyRepository(path) as repo:
                all_rows, info = {}, {}
                database_projects = []
                for entry in registered:
                    try:
                        if entry["uid"] in duplicates:
                            raise ValueError("Duplicate project UID")
                        # Older registries can identify a database without a profile.
                        if entry["profile_path"] is not None:
                            profile, database = read_profile_identity(Path(entry["profile_path"]).expanduser().resolve())
                            if profile["project_uid"] != entry["uid"] or database != path:
                                raise ValueError("Project identity mismatch")
                            entry["is_private"] |= profile.get("visibility") == "private"
                    except (OSError, ValueError, RuntimeError):
                        add_unavailable(projects, alerts, entry, "Project registration is ambiguous or invalid.")
                        remaining.remove(entry)
                        continue
                    try:
                        entity = repo.get_entity(entry["uid"])
                    except KeyError:
                        entity = None
                    if entity is None or entity["type"] != repo.project_entity_type:
                        add_unavailable(projects, alerts, entry, "Registered project is missing from its database.")
                        remaining.remove(entry)
                        continue
                    project_metadata = object_json(entity["metadata_json"])
                    entry["is_treasurer"] |= project_metadata.get("activity_kind") == "treasurer"
                    entry["is_private"] |= project_metadata.get("visibility") == "private"
                    rows = repo.list_entities(project_uid=entry["uid"])
                    for row in rows:
                        row_id = row["id"]
                        if row_id not in all_rows:
                            all_rows[row_id] = row
                            info[row_id] = object_json(row["metadata_json"])
                    project, alert = project_details(entry, rows, info, now, repo)
                    projects.append(project)
                    database_projects.append(project)
                    if alert:
                        alerts.append(alert)
                    remaining.remove(entry)
                archives, archive_evidence = archived_sources(repo, all_rows, info)
                objects, consumers = catalog_objects(repo, all_rows, info)
                objects_by_uid = {item["uid"]: item for item in objects.values()}
                # Read files once for a shared run. Its linked evidence depends on the selected project.
                runs = {
                    row["uid"]: (row_id, simulation_details(repo, row, info[row_id]))
                    for row_id, row in all_rows.items() if row["type"] in RUN_TYPES
                }
                for project in database_projects:
                    catalog = project.pop("catalog_uids")
                    visible = set(catalog)
                    project["catalog"] = [objects_by_uid[uid] for uid in catalog]
                    for simulation in project["simulations"]:
                        row_id, details = runs[simulation["uid"]]
                        archive = best_archive(archive_evidence, row_id, visible)
                        simulation["details"] = {
                            **details,
                            "archive_path": archive.get("archive_path"),
                            "archive_state": archive.get("archive_state"),
                            "related_uids": related_results(row_id, objects, consumers, visible),
                        }
                gx_input_entities = {
                    row["entity_id"]
                    for row in repo.conn.execute("SELECT DISTINCT entity_id FROM artifact WHERE kind='gx_input'")
                }
                for row_id, row in all_rows.items():
                    if row["type"] not in RUN_TYPES | POOL_TYPES | {"job"}:
                        continue
                    metadata = info[row_id]
                    machine, remote_path = entity_location(row, metadata)
                    if machine:
                        seen_machines.add(machine)
                    if (machine and remote_path and row["type"] in RUN_TYPES
                            and row["status"].lower() not in NO_REMOTE_DIRECTORY
                            and metadata.get("run_directory_exists") is not False
                            and record(metadata.get("remote_metadata")).get("exists") is not False):
                        storage.append(storage_item(
                            machine, "remote", row["name"], remote_path,
                            observed_at=observation(metadata, status=row["status"]), note="Recorded remote path",
                            archive_plan_eligible=gx_archive_plan_eligible(
                                machine, remote_path, metadata, row_id in gx_input_entities,
                            ),
                            **best_archive(archive_evidence, row_id),
                        ))
                storage.extend(archives)
                storage.extend(measured_directories(repo, all_rows, info))
                quotas.extend(quota_observations(repo))
        except (OSError, ValueError, sqlite3.Error) as error:
            message = (
                "Registered database file is missing." if isinstance(error, FileNotFoundError)
                else "DLite could not read the project database."
            )
            if not remaining:
                alerts.append({"id": f"storage:{path}", "title": "Storage records unavailable", "detail": message})
            for entry in remaining:
                add_unavailable(projects, alerts, entry, message)

    state_order = {"running": 0, "pending": 1, "attention": 2, "idle": 3, "unavailable": 4, "completed": 5}
    snapshot["projects"] = sorted(projects, key=lambda item: (state_order[item["state"]], item["name"].casefold()))
    alerts.sort(key=lambda alert: not alert["id"].endswith(":check-status"))
    snapshot["machines"] = machine_summary(seen_machines, storage, quotas)
    if database_sizes or not registry:
        snapshot["database_bytes"] = sum(database_sizes)
    if any(project["checked_at"] for project in projects):
        snapshot["hpc_status"] = "cached"
    return snapshot


def add_unavailable(
    projects: list[dict[str, Any]], alerts: list[dict[str, Any]], entry: dict[str, Any], message: str,
) -> None:
    projects.append({
        **entry, **dict.fromkeys((*RUN_STATES, "updated_at", "checked_at", "count_kind")),
        "machines": [], "simulations": None, "simulation_pools": None,
        "state": "unavailable", "message": message,
    })
    alerts.append({
        "id": f"{entry['uid']}:database", "title": "Project database unavailable",
        "detail": message, "project_uid": entry["uid"],
    })


def demo_snapshot(now: datetime) -> dict[str, Any]:
    generated = utc_stamp(now.isoformat())
    observed = utc_stamp((now - timedelta(days=2)).date().isoformat() + "T15:00:00Z")
    updated = utc_stamp((now - timedelta(days=1)).date().isoformat() + "T15:00:00Z")
    projects = []
    for uid, name, host, examples in [
        ("demo_replay", "Tungsten transport · GX replay", "Perlmutter", [
            ("Replay scan", "GX-R", "RUNNING"), ("Queued replay", "GX-R", "PENDING"),
            ("Baseline replay", "GX-R", "SUCCESS"), ("Source history", "GX", "SUCCESS"),
            ("Trace charge scan", "Tracer", "SUCCESS"),
        ]),
        ("demo_nstxu", "NSTX-U · XGC edge scan", "Polaris", [
            ("NSTX-U edge scan", "XGC1", "PENDING"), ("Reference edge run", "XGCa", "SUCCESS"),
        ]),
        ("demo_pedestal", "Pedestal · resolution scan", "Aurora", [
            ("Pedestal resolution scan", "AGIK", "SUCCESS"),
            ("High-resolution variant", "AGIK", "accepted_failure"),
            ("Alternative grid", "AGIK", "put_aside"),
        ]),
    ]:
        figure = {"uid": f"{uid}-figure", "name": "Convergence time trace", "kind": "figure",
                  "category": "Figures", "files": []}
        simulations = []
        for i, (title, kind, status) in enumerate(examples, start=1):
            state, disposition = run_presentation(status, {})
            simulation = {"uid": f"{uid}-{i}", "name": title, "kind": kind, "status": status,
                          "state": state, "disposition": disposition, "stale_activity": state == "running"}
            run_path = f"/scratch/demo/{simulation['uid']}"
            details = {
                "machine": host, "run_path": run_path, "updated_at": updated, "observed_at": observed,
                "touched_at": utc_stamp((now - timedelta(hours=i)).isoformat()),
                "related_uids": [figure["uid"]] if state == "completed" and disposition is None else [],
                "files": [{"id": f"{simulation['uid']}-input", "kind": "input", "path": f"{run_path}/input"}],
                "file_count": 1,
            }
            if simulation["status"] == "RUNNING":
                details["job_id"] = "4821071"
            if simulation["name"] == "Baseline replay":
                details.update(archive_path="hpss://nersc/demo/gx/baseline", archive_state="archived")
            simulation["details"] = details
            simulations.append(simulation)
        counts = Counter(simulation["state"] for simulation in simulations)
        dismissed = sum(simulation["disposition"] is not None for simulation in simulations)
        projects.append({
            "uid": uid, "name": name, "profile_path": None, "database_path": None,
            "database_bytes": (64 + 32 * len(simulations)) * 1024,
            "machines": [host], **{key: counts[key] for key in RUN_STATES},
            "successful": counts["completed"] - dismissed, "dismissed": dismissed, "stale": counts["running"],
            "simulations": sorted(simulations, key=simulation_order), "simulation_pools": [],
            "catalog": [figure],
            "state": project_state(counts), "count_kind": "runs", "updated_at": updated,
            "checked_at": observed,
            "message": None,
        })
    _, replay_disk = storage_item(
        "perlmutter", "disk", "Replay project data", "/scratch/demo/gx/replay",
        size=7 * TIB, observed_at=observed, note="Observed allocated bytes",
    )
    _, replay_archive = storage_item(
        "perlmutter", "archive", "Baseline replay", "/scratch/demo/gx/replay/baseline",
        observed_at=observed, archive_path="hpss://nersc/demo/gx/baseline", note="Verified directory revision",
        archive_source_kind="simulation",
    )
    _, replay_remote = storage_item(
        "perlmutter", "remote", "Replay scan", "/scratch/demo/gx/replay/scan", observed_at=observed,
        archive_plan_eligible=True,
    )
    _, queued_remote = storage_item(
        "perlmutter", "remote", "Queued replay", "/scratch/demo/gx/replay/queued", observed_at=observed,
        archive_plan_eligible=True,
    )
    _, baseline_remote = storage_item(
        "perlmutter", "remote", "Baseline replay", "/scratch/demo/gx/replay/baseline", observed_at=observed,
        archive_path=replay_archive["archive_path"], archive_state="archived",
        archive_detail="The verified archive matches the last recorded source inventory.",
        archive_plan_eligible=True,
    )
    _, older_archive = storage_item(
        "perlmutter", "archive", "Continued replay", "/scratch/demo/gx/replay/continued",
        observed_at=observed, archive_path="hpss://nersc/demo/gx/continued",
        note="Verified earlier directory revision", archive_source_kind="simulation",
    )
    _, continued_remote = storage_item(
        "perlmutter", "remote", "Continued replay", "/scratch/demo/gx/replay/continued", observed_at=updated,
        archive_path=older_archive["archive_path"], archive_state="review",
        archive_detail="The recorded source inventory changed after this archive was verified.",
        archive_plan_eligible=True,
    )
    _, xgc_remote = storage_item("polaris", "remote", "NSTX-U edge scan", "/scratch/demo/xgc/edge_scan")
    _, pedestal_remote = storage_item("aurora", "remote", "Pedestal resolution scan", "/scratch/demo/gx/pedestal")
    machines = [
        {
            "id": "perlmutter", "name": "Perlmutter", "remote_runs": 4, "archived_runs": 2,
            "known_bytes": 18 * TIB, "measured_runs": 1, "quota_used_bytes": 18 * TIB,
            "quota_limit_bytes": 20 * TIB, "updated_at": observed, "storage_scope": "SCRATCH",
            "storage": [
                replay_remote, queued_remote, baseline_remote, continued_remote,
                replay_disk, replay_archive, older_archive,
            ],
        },
        {
            "id": "polaris", "name": "Polaris", "remote_runs": 1, "archived_runs": 0,
            "known_bytes": None, "measured_runs": 0, "quota_used_bytes": None,
            "quota_limit_bytes": None, "updated_at": None, "storage_scope": None, "storage": [xgc_remote],
        },
        {
            "id": "aurora", "name": "Aurora", "remote_runs": 1, "archived_runs": 0,
            "known_bytes": None, "measured_runs": 0, "quota_used_bytes": None,
            "quota_limit_bytes": None, "updated_at": None, "storage_scope": None, "storage": [pedestal_remote],
        },
    ]
    return {
        "generated_at": generated, "mode": "demo", "projects": projects, "machines": machines,
        "database_bytes": sum(project["database_bytes"] for project in projects),
        "alerts": [{
            "id": "demo_replay:check-status", "title": "Scheduler mismatch",
            "detail": "Slurm job 4821071 reached its time limit. DLite still shows one case running.",
            "project_uid": "demo_replay",
        }],
        "hpc_status": "cached",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="Show example projects.")
    parser.add_argument("--config-dir", type=Path, help="Read projects.json from this directory.")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    snapshot = demo_snapshot(now) if args.demo else local_snapshot(now, args.config_dir)
    print(json.dumps(snapshot, ensure_ascii=False))


if __name__ == "__main__":
    main()
