from __future__ import annotations

from collections.abc import Callable
from functools import cache

from .repository import LiteRepository


PRODUCER_RELATIONS = {"produces", "generated"}
SKIP_TREE_RELATIONS = {"member_of"}


def render_entity_report(
    repo: LiteRepository, entity_uid: str, *, project_uid: str | None = None, max_depth: int = 6,
) -> str:
    """Keep both the requested entity and its dependency graph in the selected project."""
    scope = project_uid if project_uid is not None and repo.uses_project_scoping(project_uid) else None

    @cache
    def visible(entity_id: int) -> bool:
        return scope is None or repo.entity_in_project(entity_id, scope)

    try:
        entity = repo.get_entity(entity_uid)
    except KeyError:
        if project_uid is None:
            raise
        entity = None
    if entity is None or not visible(entity["id"]):
        raise ValueError(f"Unknown entity in project {project_uid!r}: {entity_uid!r}")

    lines = [
        f"# Datamak Lite Entity Report: {entity['name']}",
        "",
        f"- project: `{project_uid}`" if project_uid is not None else "- scope: entire database",
        f"- uid: `{entity['uid']}`",
        f"- type: `{entity['type']}`",
        f"- operational status: `{entity['status']}`",
        f"- scientific status: `{entity['scientific_status']}`",
    ]
    if entity["path"]:
        lines.append(f"- path: `{entity['path']}`")
    if entity["description"]:
        lines.extend(["", entity["description"]])

    notes = repo.notes_for_entity(int(entity["id"]))
    if notes:
        lines.extend(["", "## Notes"])
        for note in notes:
            prefix = f"{note['note_type']}"
            if note["author"]:
                prefix += f" by {note['author']}"
            lines.extend([f"- **{prefix}:** {note['markdown_text']}"])

    artifacts = repo.artifacts_for_entity(int(entity["id"]))
    if artifacts:
        lines.extend(["", "## Artifacts"])
        for artifact in artifacts:
            exists = _artifact_location_label(str(artifact["path"]), bool(artifact["exists_on_disk"]))
            lines.append(f"- `{artifact['kind']}`: `{artifact['path']}` ({exists})")

    metrics = repo.metrics_for_entity(int(entity["id"]))
    if metrics:
        lines.extend(["", "## Metrics"])
        for metric in metrics:
            value = "" if metric["value"] is None else f" = {metric['value']:g}"
            unit = "" if not metric["unit"] else f" {metric['unit']}"
            lines.append(f"- `{metric['name']}`{value}{unit}")

    lines.extend(["", "## Direct Relations"])
    outgoing = repo.outgoing_relations(int(entity["id"]))
    incoming = repo.incoming_relations(int(entity["id"]))
    if not outgoing and not incoming:
        lines.append("- none")
    omitted = False
    for rel in outgoing:
        if visible(rel["target_entity_id"]):
            lines.append(f"- `{entity['uid']}` --{rel['relation_type']}--> `{rel['target_uid']}`")
        else:
            omitted = True
    for rel in incoming:
        # A direct link to the selected project already proves membership.
        direct_member = entity_uid == scope and rel["relation_type"] == "member_of"
        if direct_member or visible(rel["source_entity_id"]):
            lines.append(f"- `{rel['source_uid']}` --{rel['relation_type']}--> `{entity['uid']}`")
        else:
            omitted = True
    if omitted:
        lines.append("- Relations outside project scope omitted.")

    lines.extend(["", "## Dependency View"])
    tree_lines = _render_dependency_tree(repo, entity["id"], entity["uid"], visible, max_depth=max_depth)
    lines.extend(tree_lines or ["- no upstream dependencies found"])

    return "\n".join(lines) + "\n"


def _artifact_location_label(path: str, exists_on_disk: bool) -> str:
    if exists_on_disk:
        return "exists locally"
    if _looks_like_remote_hpc_path(path):
        return "remote path; not checked locally"
    return "not found locally"


def _looks_like_remote_hpc_path(path: str) -> bool:
    return path.startswith((
        "/pscratch/",
        "/global/",
        "/grand/",
        "/flare/",
        "/eagle/",
        "/lus/",
    ))


def _render_dependency_tree(
    repo: LiteRepository,
    entity_id: int,
    entity_uid: str,
    visible: Callable[[int], bool],
    *,
    max_depth: int,
    depth: int = 0,
    visited: set[int] | None = None,
) -> list[str]:
    if visited is None:
        visited = set()
    if entity_id in visited or depth >= max_depth:
        return []
    visited.add(entity_id)

    lines: list[str] = []
    indent = "  " * depth
    omitted = False
    for rel in repo.outgoing_relations(entity_id):
        if rel["relation_type"] in SKIP_TREE_RELATIONS:
            continue
        target_id = rel["target_entity_id"]
        if not visible(target_id):
            omitted = True
            continue
        seen = "; already shown" if target_id in visited else ""
        lines.append(
            f"{indent}- `{entity_uid}` --{rel['relation_type']}--> "
            f"`{rel['target_uid']}` ({rel['target_type']}: {rel['target_name']}{seen})"
        )
        if not seen:
            lines.extend(_render_dependency_tree(
                repo, target_id, rel["target_uid"], visible, max_depth=max_depth, depth=depth + 1, visited=visited,
            ))

    # If the current entity is a file/dataset, include its producers.  This is
    # what makes "figure -> pool -> history file <- simulation" readable.
    for rel in repo.incoming_relations(entity_id):
        if rel["relation_type"] not in PRODUCER_RELATIONS:
            continue
        if not visible(rel["source_entity_id"]):
            omitted = True
            continue
        if rel["source_entity_id"] in visited:
            continue
        lines.append(
            f"{indent}- `{rel['source_uid']}` --{rel['relation_type']}--> "
            f"`{entity_uid}` ({rel['source_type']}: {rel['source_name']})"
        )
    if omitted:
        lines.append(f"{indent}- Dependencies outside project scope omitted.")
    return lines
