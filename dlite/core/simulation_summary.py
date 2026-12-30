"""Read-only simulation identities, clocks and pool badges for catalog views."""
from __future__ import annotations

import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .db import has_event_table, id_batches
from .project_metadata import STATUS_SYNC_OBSERVATION, latest
from .repository import LiteRepository
from .restart import attempt_id
from .run_evidence import (
    POOL_TYPES, RUN_TYPES, current_attempt_metadata, current_job_id, entity_location, has_recorded_activity, object_json,
    recorded_job_id, run_presentation, stale_activity,
)
from .simulation_times import simulation_observation, simulation_times
from .timing_evidence import recovered_times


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


def laptop_target(metadata: dict) -> bool:
    return (metadata.get("target_machine") or metadata.get("machine")) in ("local", "laptop")


def simulation_location(row: sqlite3.Row, metadata: dict[str, Any]) -> tuple[str | None, str | None]:
    # A local copy of a deck is not enough to identify where it ran.
    if laptop_target(metadata):
        return "laptop", row["path"]
    machine, path = entity_location(row, metadata, catalog=True)
    # A host label alone can also resolve to "laptop" on a nonstandard path.
    return (None, None) if machine == "laptop" else (machine, path)


@dataclass(frozen=True)
class RunIdentity:
    machine: str | None
    code: str | None
    pool_uids: tuple[str, ...]


def linked_pool_runs(
    repo: LiteRepository, runs: list[sqlite3.Row], pool_ids: set[int],
    *, projects: dict[int, set[str]] | None = None,
) -> dict[int, list[sqlite3.Row]]:
    """A link is visible only when its two endpoints share a selected project."""
    members = defaultdict(list)
    if not runs or not pool_ids:
        return members
    selected = {row["id"]: row for row in runs}
    for placeholders, batch in id_batches(pool_ids):
        for source, target in repo.conn.execute(
            f"""SELECT source_entity_id, target_entity_id FROM relation
                WHERE relation_type='member_of' AND target_entity_id IN ({placeholders})""", batch,
        ):
            if source in selected and (projects is None or not projects[source].isdisjoint(projects[target])):
                members[target].append(selected[source])
    return members


def run_identities(
    runs: list[sqlite3.Row], pools: list[sqlite3.Row], members: dict[int, list[sqlite3.Row]],
    metadata: dict[int, dict], *, projects: dict[int, set[str]] | None = None,
) -> dict[int, RunIdentity]:
    """An explicit run wins. A pool hint may supply a site but never establishes membership."""
    pool_ids = {pool["uid"]: pool["id"] for pool in pools}
    hosts = {pool["id"]: simulation_location(pool, metadata[pool["id"]])[0] for pool in pools}
    parents = defaultdict(set)
    codes = defaultdict(set)
    for pool in pools:
        code = recorded_simulation_kind(metadata[pool["id"]])
        for run in members.get(pool["id"], ()):
            parents[run["id"]].add(pool["uid"])
            if code:
                codes[run["id"]].add(code)
    result = {}
    for run in runs:
        key = run["id"]
        info = metadata[key]
        code = recorded_simulation_kind(info)
        if not code and len(codes[key]) == 1:
            code = next(iter(codes[key]))
        machine = simulation_location(run, info)[0]
        if not machine:
            candidates = parents[key].copy()
            for field in ("parent_pool_uid", "pool_uid"):
                hint = info.get(field)
                if isinstance(hint, str) and hint:
                    candidates.add(hint)
            if len(candidates) == 1:
                parent = pool_ids.get(next(iter(candidates)))
                if parent is not None and (projects is None or not projects[key].isdisjoint(projects[parent])):
                    machine = hosts[parent]
        result[key] = RunIdentity(machine, code, tuple(sorted(parents[key])))
    return result


def simulation_badge(status: str, state: str, disposition: str | None, stale: bool) -> dict:
    """Match on both state and title. Completed synonyms share a badge, failure labels can differ."""
    if disposition is not None:
        return {"state": "dismissed", "title": None}
    if stale:
        return {"state": "attention", "title": "Stale status"}
    label = status.strip().lower()
    title = None
    if label.startswith("walltime_stopped") or label == "stopped_walltime_limit":
        title = "Stopped · wall time"
    elif label == "started_then_stopped_before_f3d":
        title = "Stopped · before f3d"
    elif state in ("attention", "other") and label:
        title = label.replace("_", " ").title()
    return {"state": state, "title": title}


def run_display(
    row: sqlite3.Row, metadata: dict, now: datetime, *, observed_at: str | None = None,
) -> dict:
    state, disposition = run_presentation(row["status"], metadata)
    observed_at = observed_at or simulation_observation(row["status"], metadata)
    stale = state in ("running", "pending") and stale_activity(row, metadata, now, observed_at=observed_at)
    return {"state": state, "disposition": disposition, "stale_activity": stale,
            "badge": simulation_badge(row["status"], state, disposition, stale)}


def matching_times(members: list[dict]) -> dict:
    """Rank by matching members only. Keep the winning date and its provenance together."""
    # Break ties by UID, independent of iteration order and subsequent status polls.
    activity = latest([m.get("activity_at") for m in members])
    winner = min((m for m in members if activity and m.get("activity_at") == activity),
                 key=lambda m: m["uid"], default={})
    return {
        "matched_count": len(members), "activity_at": activity,
        "activity_source": winner.get("activity_source"), "activity_estimated": winner.get("activity_estimated", False),
        "observed_at": latest([m.get("observed_at") for m in members]),
        "updated_at": latest([m.get("updated_at") for m in members]),
    }


def pool_summary(pool: sqlite3.Row, members: list[dict]) -> dict:
    """Summarize all visible members before display filters. Never change the recorded header."""
    badges = {(m["badge"]["state"], m["badge"]["title"]) for m in members}
    state = title = None
    if any(key == "running" for key, _ in badges):
        state = "running"
    elif len(badges) == 1:
        state, title = next(iter(badges))
    elif badges:
        state = "mixed"
    return {
        "pool_uid": pool["uid"], "recorded_status": pool["status"], "derived_status": state, "title": title,
        "total": len(members), "counts": dict(sorted(Counter(m["status"] for m in members).items())),
        "stale_count": sum(m["stale_activity"] for m in members),
        "dismissed_count": sum(m["disposition"] is not None for m in members),
        "machines": sorted({m["machine"] for m in members if m["machine"]}),
        "codes": sorted({m["code"] for m in members if m["code"]}),
    }


def _attempts(repo: LiteRepository, selected: list[int]) -> dict[int, list[dict]]:
    """Keep the dashboard's five latest attempts per synchronized run, newest first."""
    history = defaultdict(list)
    if not selected or not has_event_table(repo.conn):
        return history
    for placeholders, batch in id_batches(selected):
        for key, raw, status in repo.conn.execute(
            f"""SELECT entity_id, metadata_json, status FROM event
                WHERE event_type='remote_attempt' AND entity_id IN ({placeholders})
                ORDER BY entity_id DESC, id DESC""", batch,
        ):
            if len(history[key]) < 5:
                history[key].append(dict(object_json(raw), status=status))
    return history


def catalog_runs(
    repo: LiteRepository, rows: list[sqlite3.Row], *, now: datetime | None = None,
    projects: dict[int, set[str]] | None = None,
) -> tuple[dict[str, dict], dict[str, dict]]:
    """Build run evidence and pool summaries from already scoped rows in one database snapshot."""
    now = now or datetime.now(timezone.utc)
    runs = [row for row in rows if row["type"] in RUN_TYPES]
    pools = [row for row in rows if row["type"] in POOL_TYPES]
    info = {row["id"]: object_json(row["metadata_json"]) for row in runs + pools}
    members = linked_pool_runs(repo, runs, {p["id"] for p in pools}, projects=projects)
    identities = run_identities(runs, pools, members, info, projects=projects)
    recovered = recovered_times(repo.conn, {row["id"]: row for row in runs}, info)
    attempts = _attempts(repo, [row["id"] for row in runs if info[row["id"]].get(STATUS_SYNC_OBSERVATION)])
    simulations = {}
    for row in runs:
        key, status = row["id"], row["status"]
        identity, metadata = identities[key], current_attempt_metadata(info[key])
        times = simulation_times(row, metadata, attempts=attempts.get(key, ()), recovered=recovered.get(key), now=now)
        simulations[row["uid"]] = {
            "uid": row["uid"], "status": status, "scientific": row["scientific_status"],
            "machine": identity.machine, "code": identity.code, "pool_uids": list(identity.pool_uids),
            "job_id": recorded_job_id(metadata, status), "current_job_id": current_job_id(metadata, status),
            "attempt_id": attempt_id(metadata), "active": has_recorded_activity(status, metadata),
            **run_display(row, metadata, now, observed_at=times["observed_at"]), **times,
        }
    summaries = {}
    for pool in pools:
        cases = [simulations[r["uid"]] for r in members.get(pool["id"], ())]
        summaries[pool["uid"]] = {**pool_summary(pool, cases), **matching_times(cases)}
    return simulations, summaries
