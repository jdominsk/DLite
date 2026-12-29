"""Small, project-scoped catalog reads for agent workflows."""
from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .project_coverage import build_project_coverage
from .project_metadata import may_contain_observation, observation
from .project_read import CatalogSource
from .run_evidence import (
    POOL_TYPES, RUN_TYPES, has_recorded_activity, object_json, recorded_job_id, run_state, stale_activity,
)
from .user_config import list_registered_projects, private_registration


PAGE_SIZE = 10
MAX_RESPONSE_BYTES = 16 * 1024


def compact_uid(source: CatalogSource) -> str:
    if not source.project_uid:
        raise ValueError("Choose a project profile or --project-uid UID for a compact read.")
    if source.registered_private or source.profile.get("visibility") == "private":
        raise ValueError("Private projects are excluded from compact reads.")
    return source.project_uid


def check_cursor(cursor: int) -> None:
    if type(cursor) is not int or not 0 <= cursor < 2**63:
        raise ValueError("Use a nonnegative integer cursor in SQLite's offset range.")


def find_projects(
    query: str = "", *, config_dir: Path | None = None, allowed: frozenset[str] | None = None, cursor: int = 0,
) -> dict[str, Any]:
    """Offer candidates without inferring a project from a default or workspace."""
    check_cursor(cursor)
    term = query.strip().casefold()
    matches = []
    for entry in list_registered_projects(config_dir):
        uid = entry.get("uid")
        if not uid or (allowed is not None and uid not in allowed):
            continue
        name = entry.get("name") or uid
        if term not in uid.casefold() and term not in name.casefold():
            continue
        if not private_registration(entry):
            matches.append({"uid": uid, "name": name})
    end = cursor + 5
    return {"matches": matches[cursor:end], "total": len(matches), "ambiguous": len(matches) > 1,
            "next_cursor": end if end < len(matches) else None}


@dataclass(frozen=True)
class Activity:
    observed_at: str | None
    active: bool
    stale: bool


def _activity(row: sqlite3.Row, metadata: dict, now: datetime) -> Activity:
    status = row["status"]
    active = has_recorded_activity(status, metadata)
    return Activity(observation(metadata, status=status), active, active and stale_activity(row, metadata, now))


def project_summary(source: CatalogSource, *, now: datetime | None = None) -> dict[str, Any]:
    """Count raw run labels separately from scientific decisions and other objects."""
    uid = compact_uid(source)
    now = now or datetime.now(timezone.utc)
    types, operational, scientific = Counter(), Counter(), Counter()
    active = stale = undated_active = undated = attention = 0
    oldest = newest = None
    with source.open() as repo:
        coverage = build_project_coverage(repo, uid)
        query = "SELECT type, path, status, scientific_status, metadata_json FROM entity"
        params = ()
        if not coverage.legacy_fallback:
            # The project was validated above. Start from its direct members instead
            # of probing membership for every record in the shared database.
            query += """ WHERE id IN (
                SELECT id FROM entity WHERE uid=?
                UNION ALL
                SELECT source_entity_id FROM relation
                WHERE target_entity_id=(SELECT id FROM entity WHERE uid=?) AND relation_type='member_of'
            )"""
            params = (uid, uid)
        rows = repo.conn.execute(query, params)
        for row in rows:
            kind = row["type"]
            types[kind] += 1
            if kind not in RUN_TYPES:
                continue
            status = row["status"]
            operational[status] += 1
            scientific[row["scientific_status"]] += 1
            state = run_state(status)
            attention += state == "attention"
            raw = row["metadata_json"]
            if state not in ("running", "pending") and not may_contain_observation(raw):
                undated += 1
                continue
            evidence = _activity(row, object_json(raw), now)
            active += evidence.active
            stale += evidence.stale
            if stamp := evidence.observed_at:
                oldest = min(oldest or stamp, stamp)
                newest = max(newest or stamp, stamp)
            else:
                undated += 1
                undated_active += evidence.active

    result = {
        "project_uid": uid, "scope": "legacy" if coverage.legacy_fallback else "direct",
        "source": "catalog", "live_checked": False, "entities": types.total(),
        "simulations": operational.total(), "attention": attention,
        "activity": {"active": active, "stale": stale, "undated": undated_active},
        "observations": {"oldest": oldest, "newest": newest, "undated": undated},
        "outside": {"linked": coverage.linked_external, "pool_cases": coverage.pool_cases_outside},
    }
    # Status and type names are open-ended. Make any omitted population explicit.
    for key, counts in (("types", types), ("operational", operational), ("scientific", scientific)):
        shown = dict(counts.most_common(PAGE_SIZE))
        result[key] = shown
        if len(counts) > len(shown):
            result[key + "_omitted"] = counts.total() - sum(shown.values())
    return result


def run_activity(row: sqlite3.Row, metadata: dict, now: datetime) -> dict[str, Any]:
    """Recorded identifiers and freshness for a run page or a single progress inquiry."""
    evidence = _activity(row, metadata, now)
    attempt = metadata.get("attempt_id")
    return {
        "job_id": recorded_job_id(metadata, row["status"]),
        "attempt_id": attempt if type(attempt) in (int, str) else None,
        "observed_at": evidence.observed_at, "active": evidence.active, "stale": evidence.stale,
    }


def find_runs(
    source: CatalogSource, *, pool_uid: str | None = None, state: str | None = None,
    cursor: int = 0, now: datetime | None = None,
) -> dict[str, Any]:
    """Page by UID in a single snapshot. A pool filter never expands the project."""
    uid = compact_uid(source)
    check_cursor(cursor)
    now = now or datetime.now(timezone.utc)
    with source.open() as repo:
        scoped = repo.uses_project_scoping(uid)
        scope, bindings = repo.project_scope_sql(uid if scoped else None)
        placeholders = ",".join("?" for _ in RUN_TYPES)
        query = f"FROM entity e WHERE e.type IN ({placeholders}) {scope}"
        params = [*sorted(RUN_TYPES), *bindings]
        if pool_uid is not None:
            pool = repo.conn.execute(f"SELECT e.id, e.type FROM entity e WHERE e.uid=? {scope}",
                                     (pool_uid, *bindings)).fetchone()
            if pool is None or pool["type"] not in POOL_TYPES:
                raise ValueError("Expected a pool in the selected project.")
            query += """ AND EXISTS (SELECT 1 FROM relation m WHERE m.source_entity_id=e.id
                        AND m.target_entity_id=? AND m.relation_type='member_of')"""
            params.append(pool["id"])
        if state is not None:
            query += " AND lower(trim(e.status))=?"
            params.append(state.strip().lower())
        total = repo.conn.execute(f"SELECT COUNT(*) {query}", params).fetchone()[0]
        rows = repo.conn.execute(
            f"""SELECT e.uid, e.status, e.scientific_status, e.path, e.metadata_json
                {query} ORDER BY e.uid LIMIT ? OFFSET ?""", (*params, PAGE_SIZE, cursor),
        )
        runs = [
            {"uid": row["uid"], "status": row["status"], "scientific": row["scientific_status"],
             **run_activity(row, object_json(row["metadata_json"]), now)}
            for row in rows
        ]
    return {
        "project_uid": uid, "scope": "direct" if scoped else "legacy", "source": "catalog",
        "live_checked": False, "total": total, "runs": runs,
        "next_cursor": cursor + len(runs) if cursor + len(runs) < total else None,
    }
