from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def normalize_project_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Read historical project metadata without changing identifiers or paths."""
    fields = dict(data)
    for key in ("uid", "uids", "name", "type", "type_template"):
        legacy = f"campaign_{key}"
        if legacy in fields:
            fields.setdefault(f"project_{key}", fields.pop(legacy))
    if fields.get("project_type") == "xgc_west_edge_campaign":
        fields["project_type"] = "xgc_west_edge_project"
    return fields


STATUS_SYNC_OBSERVATION = "remote_status_sync"
OBSERVATION_TIMES = (
    "checked_at", "last_status_check_utc", "last_progress_check_utc", "status_observed_at",
    "status_observed_at_utc", "last_observed_at", "last_seen_at",
)
_OBSERVATION_FIELDS = frozenset((*OBSERVATION_TIMES, "last_status_check", "scheduler", STATUS_SYNC_OBSERVATION))


def may_contain_observation(raw: str) -> bool:
    """Only skip decoding if no observation key is possible, including escaped JSON keys."""
    return (not isinstance(raw, str) or "\\" in raw or "remote_status_checked_at" in raw
            or any(key in raw for key in _OBSERVATION_FIELDS))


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


def observation(metadata: dict[str, Any], *, status: str | None = None) -> str | None:
    if _OBSERVATION_FIELDS.isdisjoint(metadata):
        return None
    dates = [metadata.get(key) for key in OBSERVATION_TIMES]
    last_check = record(metadata.get("last_status_check"))
    scheduler = record(metadata.get("scheduler"))
    dates.extend([last_check.get("observed_at_utc"), scheduler.get("checked_at")])
    status_sync = record(metadata.get(STATUS_SYNC_OBSERVATION))
    if status is not None and status_sync.get("local_status") == status:
        dates.append(status_sync.get("observed_at"))
    return latest([utc_stamp(value) for value in dates])
