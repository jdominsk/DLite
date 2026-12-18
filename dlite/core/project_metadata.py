from __future__ import annotations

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
