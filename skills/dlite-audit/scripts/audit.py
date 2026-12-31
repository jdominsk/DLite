"""Report catalog evidence for one DLite project without contacting a remote host."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys

# Use the DLite checkout containing this script, even from a different workspace.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from dlite.core.agent_read import MAX_RESPONSE_BYTES, PAGE_SIZE, check_cursor, compact_uid
from dlite.core.attempt_history import attempt_history, progress_fields
from dlite.core.project_coverage import build_project_coverage
from dlite.core.project_metadata import STATUS_SYNC_OBSERVATION, record
from dlite.core.project_read import CatalogSource, resolve_catalog
from dlite.core.run_evidence import RUN_TYPES, run_state
from dlite.core.simulation_summary import run_display
from dlite.core.simulation_times import same_execution, simulation_times
from dlite.core.timing_evidence import recovered_times


FINDINGS = (
    "prepared_with_worker_end", "stale_activity", "estimated_activity", "completed_without_activity_date",
    "attempt_conflict", "partial_checkpoint", "saved_ahead_of_completed", "invalid_metadata",
)


def review_flags(row: sqlite3.Row, metadata: dict, times: dict, now: datetime) -> list[str]:
    """Return observations to investigate, never proposed replacement statuses."""
    status = row["status"]
    flags = []
    if run_display(row, metadata, now, observed_at=times["observed_at"])["stale_activity"]:
        flags.append("stale_activity")
    if status.strip().casefold() == "prepared" and times["activity_source"] == "Worker end time":
        flags.append("prepared_with_worker_end")
    if times["activity_estimated"]:
        flags.append("estimated_activity")
    elif run_state(status) == "completed" and not times["activity_at"]:
        flags.append("completed_without_activity_date")

    sync = record(metadata.get(STATUS_SYNC_OBSERVATION))
    if sync.get("local_status") == status:
        # current_job_id normally prefers the sync itself. Compare the other recorded fields.
        local = {k: v for k, v in metadata.items() if k != STATUS_SYNC_OBSERVATION}
        if not same_execution(local, status, sync):
            flags.append("attempt_conflict")
    progress = progress_fields(metadata)
    if ("checkpoint_path" in progress) != ("saved_step" in progress):
        flags.append("partial_checkpoint")
    if "saved_step" in progress and "completed_step" in progress:
        if progress["saved_step"] > progress["completed_step"]:
            flags.append("saved_ahead_of_completed")
    return flags


def audit(source: CatalogSource, *, entity: str | None = None, finding: str | None = None,
          cursor: int = 0) -> dict:
    uid = compact_uid(source)
    check_cursor(cursor)
    now = datetime.now(timezone.utc)
    with source.open() as repo:
        project = json.loads(repo.get_entity(uid)["metadata_json"])
        if not isinstance(project, dict):
            raise ValueError("Cannot verify project visibility. Expected a project metadata object.")
        if project.get("visibility") == "private":
            raise ValueError("Private projects are excluded from the audit.")
        coverage = build_project_coverage(repo, uid)
        if entity is None:
            rows = {r["id"]: r for r in repo.list_entities(project_uid=uid) if r["type"] in RUN_TYPES}
        else:
            row = repo.get_entity(entity)
            if row["type"] not in RUN_TYPES or not (coverage.legacy_fallback or repo.entity_in_project(row["id"], uid)):
                raise ValueError("Expected a simulation in the selected project.")
            rows = {row["id"]: row}
        info = {}
        for key, row in rows.items():
            try:
                data = json.loads(row["metadata_json"])
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict):
                info[key] = data
        # Exclude invalid metadata from matching, so missing identifiers cannot attach old evidence.
        recovered = recovered_times(repo.conn, {k: rows[k] for k in info}, info)
        groups = {}
        page = []
        flagged = 0
        for key in sorted(rows, key=lambda k: rows[k]["uid"]):
            row = rows[key]
            if key in info:
                metadata = info[key]
                attempts = attempt_history(repo.conn, key) if record(metadata.get(STATUS_SYNC_OBSERVATION)) else []
                times = simulation_times(row, metadata, attempts=attempts, recovered=recovered.get(key), now=now)
                flags = review_flags(row, metadata, times, now)
            else:
                times, flags = {}, ["invalid_metadata"]
            flagged += bool(flags)
            for flag in flags:
                group = groups.setdefault(flag, {"count": 0, "examples": []})
                group["count"] += 1
                if len(group["examples"]) < 2:
                    group["examples"].append(row["uid"])
            if entity is not None or (finding in flags and cursor < groups[finding]["count"] <= cursor + PAGE_SIZE):
                page.append({"uid": row["uid"], "status": row["status"], **times, "flags": flags})

    result = {"project_uid": uid, "scope": "legacy" if coverage.legacy_fallback else "direct",
              "live_checked": False, "simulations_checked": len(rows), "flagged": flagged}
    if entity is not None:
        return {**result, "simulation": page[0]}
    if finding is not None:
        total = groups[finding]["count"] if finding in groups else 0
        return {**result, "finding": finding, "total": total, "items": page,
                "next_cursor": cursor + PAGE_SIZE if cursor + PAGE_SIZE < total else None}
    outside = None if coverage.legacy_fallback else {
        "linked_external": coverage.linked_external, "unassigned": coverage.unassigned,
        "pool_cases_outside": coverage.pool_cases_outside, "pool_cases_unassigned": coverage.pool_cases_unassigned,
    }
    return {**result, "outside": outside, "findings": groups}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--project-uid")
    target.add_argument("--profile", type=Path)
    detail = parser.add_mutually_exclusive_group()
    detail.add_argument("--entity", help="Inspect one simulation's three dates and review flags.")
    detail.add_argument("--finding", choices=FINDINGS, help="Page through one category from the summary.")
    parser.add_argument("--cursor", type=int, default=0)
    args = parser.parse_args()
    if args.cursor and not args.finding:
        parser.error("--cursor requires --finding")
    try:
        source = resolve_catalog(args.profile, project_uid=args.project_uid)
        result = audit(source, entity=args.entity, finding=args.finding, cursor=args.cursor)
        output = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        if len(output.encode()) > MAX_RESPONSE_BYTES:
            raise ValueError("Audit response exceeds the compact read limit. Select one simulation.")
    except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
        parser.error(str(exc))
    print(output)


if __name__ == "__main__":
    main()
