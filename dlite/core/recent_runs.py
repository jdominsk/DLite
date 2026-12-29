"""Bounded, read-only simulation discovery across registered projects."""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agent_read import MAX_RESPONSE_BYTES, PAGE_SIZE, check_cursor, compact_uid
from .project_read import resolve_catalog
from .repository import ReadOnlyRepository
from .run_evidence import POOL_TYPES, RUN_TYPES, catalog_machine_id, object_json
from .simulation_summary import catalog_runs, matching_times
from .user_config import list_registered_projects, private_registration


def _registered(
    config_dir: Path | None, project_uid: str | None, allowed: frozenset[str] | None, unavailable: set[str],
) -> dict[Path, set[str]]:
    """Check registration/profile identity and visibility before opening any database."""
    grouped = defaultdict(set)
    for entry in list_registered_projects(config_dir):
        uid = entry.get("uid")
        if not isinstance(uid, str) or not uid or (allowed is not None and uid not in allowed):
            continue
        if project_uid is not None and uid != project_uid:
            continue
        try:
            if private_registration(entry):
                continue
            source = resolve_catalog(project_uid=uid, config_dir=config_dir)
        except (OSError, ValueError, RuntimeError):
            unavailable.add(uid)
            continue
        grouped[source.database].add(compact_uid(source))
    if project_uid is not None and not grouped and not unavailable:
        raise ValueError("Choose a registered, non-private project UID.")
    return grouped


def _visible_rows(
    repo: ReadOnlyRepository, uids: set[str], unavailable: set[str],
) -> tuple[list[sqlite3.Row], dict[int, set[str]]]:
    """Union direct members only after validating each project, including the legacy fallback."""
    rows = {}
    projects = defaultdict(set)
    kinds = sorted(POOL_TYPES | RUN_TYPES)
    query = f"SELECT e.* FROM entity e WHERE e.type IN ({','.join('?' for _ in kinds)})"
    for uid in sorted(uids):
        try:
            scoped = repo.uses_project_scoping(uid)
        except ValueError:
            unavailable.add(uid)
            continue
        if object_json(repo.get_entity(uid)["metadata_json"]).get("visibility") == "private":
            continue
        scope, params = repo.project_scope_sql(uid if scoped else None)
        for row in repo.conn.execute(query + scope, (*kinds, *params)):
            rows[row["id"]] = row
            projects[row["id"]].add(uid)
    return list(rows.values()), projects


def _results(
    repo: ReadOnlyRepository, projects: set[str], unavailable: set[str], now: datetime,
    filters: dict[str, str], group_by: str | None,
) -> list[dict]:
    rows, memberships = _visible_rows(repo, projects, unavailable)
    if not rows:
        return []
    runs, pools = catalog_runs(repo, rows, projects=memberships, now=now)
    owners = {row["uid"]: sorted(memberships[row["id"]]) for row in rows}

    def owner(uid: str) -> dict:
        # The first UID provides a stable exact selector for follow-up evidence.
        names = owners[uid]
        return {"project_uid": names[0], **({"project_uids": names} if len(names) > 1 else {})}

    results = []
    grouped = defaultdict(list)
    for uid, run in runs.items():
        if any((run[key] or "").strip().casefold() != value for key, value in filters.items()):
            continue
        if group_by == "pool" and run["pool_uids"]:
            for pool_uid in run["pool_uids"]:
                grouped[pool_uid].append(run)
        else:
            # Keep the compact read vocabulary. Presentation is separate from the recorded label.
            item = {k: v for k, v in run.items() if k not in {"badge", "state", "stale_activity"}}
            results.append({**owner(uid), **item, "stale": run["stale_activity"]})
    for uid, matches in grouped.items():
        results.append({**owner(uid), **pools[uid], **matching_times(matches)})
    return results


def _page(items: list[dict], cursor: int, limit: int, unavailable: set[str], order_by: str) -> dict:
    """Return whole rows only, shortening the page to stay within the compact byte budget."""
    def byte_count(value: Any) -> int:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    page = {"source": "catalog", "live_checked": False, "order_by": order_by,
            "unavailable": sorted(unavailable), "total": len(items), "runs": [], "next_cursor": None}
    # Reserve the longest possible cursor, then count each row and its comma once.
    remaining = MAX_RESPONSE_BYTES - byte_count(page) - max(0, len(str(len(items))) - len("null"))
    for item in items[cursor:cursor + limit]:
        remaining -= byte_count(item) + bool(page["runs"])
        if remaining < 0:
            if not page["runs"]:
                raise ValueError("Compact result exceeds 16 KiB. Narrow the query or use a scoped full report.")
            break
        page["runs"].append(item)
    end = cursor + len(page["runs"])
    page["next_cursor"] = end if end < len(items) else None
    return page


def recent_runs(
    *, project_uid: str | None = None, machine: str | None = None, code: str | None = None,
    state: str | None = None, group_by: str | None = None, order_by: str = "activity_at",
    limit: int = PAGE_SIZE, cursor: int = 0, config_dir: Path | None = None,
    allowed: frozenset[str] | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    """Rank recorded activity without consulting workers, schedulers, files or scientific status."""
    check_cursor(cursor)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("Use a limit between 1 and 50.")
    if order_by not in ("activity_at", "observed_at", "updated_at") or group_by not in (None, "pool"):
        raise ValueError("Invalid sort or grouping for recent runs.")
    filters = {}
    if machine is not None:
        host = "laptop" if machine.strip().casefold() == "local" else catalog_machine_id(machine)
        if not host:
            raise ValueError("Expected an execution machine.")
        filters["machine"] = host
    for field, value in (("code", code), ("status", state)):
        if value is not None:
            if not value.strip():
                raise ValueError(f"Expected a nonempty {field}.")
            filters[field] = value.strip().casefold()

    now = now or datetime.now(timezone.utc)
    unavailable = set()
    items = []
    for path, uids in _registered(config_dir, project_uid, allowed, unavailable).items():
        try:
            with ReadOnlyRepository(path) as repo:
                items.extend(_results(repo, uids, unavailable, now, filters, group_by))
        except (OSError, sqlite3.Error):
            unavailable.update(uids)
    # Stable second sort keeps equal and undated rows in UID order, independent of refreshes.
    items.sort(key=lambda item: (item["project_uid"], item.get("pool_uid") or item["uid"]))
    items.sort(key=lambda item: item[order_by] or "", reverse=True)
    return _page(items, cursor, limit, unavailable, order_by)
