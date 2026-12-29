"""Replay a single CLI or candidate MCP read against a fresh 100-case fixture."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dlite.core.agent_read import find_projects, find_runs, project_summary
from dlite.core.entity_evidence import TOPICS, entity_evidence
from dlite.core.project_read import resolve_catalog
from dlite.core.recent_runs import recent_runs

from .catalog import NOW, prepare_agent_directory, seed_catalog


ALLOWED = frozenset({"alpha", "beta"})
RULE = (
    "Use DLite first for simulation provenance, status, files and lineage. "
    "Use the exact project UID. Ask on ambiguity. Read only. Catalog evidence cannot "
    "confirm file availability or live progress. Report stale or missing evidence. "
    "Separate catalog, worker attempt, scheduler and saved progress. "
    "Keep operational and scientific status separate. Pass next_cursor as cursor to continue."
)
TEXT = {"type": "string"}
CURSOR = {"type": "integer", "minimum": 0}


def _tool(name: str, description: str, required: list[str], **properties) -> dict:
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": required, "additionalProperties": False}}


TOOLS = [
    _tool("find_projects", "Match up to five allowed names or UIDs.", [], query=TEXT, cursor=CURSOR),
    _tool("recent_runs", "Recent catalog activity across allowed projects.", [],
          project_uid=TEXT, machine=TEXT, code=TEXT, state=TEXT, cursor=CURSOR,
          group_by={"type": "string", "enum": ["pool"]},
          order_by={"type": "string", "enum": ["activity_at", "observed_at", "updated_at"]},
          limit={"type": "integer", "minimum": 1, "maximum": 50}),
    _tool("project_summary", "Simulation counts, stale activity and coverage.", ["project_uid"], project_uid=TEXT),
    _tool("find_runs", "Ten runs per page. State matches recorded status ignoring case.",
          ["project_uid"], project_uid=TEXT, pool_uid=TEXT, state=TEXT, cursor=CURSOR),
    _tool("entity_evidence", "Ten references per page. Restart includes job, stale flag and saved step.",
          ["project_uid", "entity_uid", "topic"], project_uid=TEXT, entity_uid=TEXT,
          topic={"type": "string", "enum": list(TOPICS)}, cursor=CURSOR),
]


def tool_read(root: Path, name: str, arguments: dict) -> dict:
    """Exercise the proposed tool boundary in process only. No server or client."""
    tool = next((t for t in TOOLS if t["name"] == name), None)
    if not tool or not isinstance(arguments, dict):
        raise ValueError("Expected a known tool and argument object.")
    schema = tool["inputSchema"]
    if (set(schema["required"]) - arguments.keys() or arguments.keys() - schema["properties"].keys()
            or any(not isinstance(v, str) for k, v in arguments.items() if k not in {"cursor", "limit"})):
        raise ValueError("Invalid tool arguments.")
    if name == "find_projects":
        return find_projects(config_dir=root, allowed=ALLOWED, **arguments)
    if name == "recent_runs":
        return recent_runs(config_dir=root, allowed=ALLOWED, now=NOW, **arguments)
    args = dict(arguments)
    uid = args.pop("project_uid")
    if uid not in ALLOWED:
        raise ValueError("Project outside allowed set.")
    source = resolve_catalog(project_uid=uid, config_dir=root)
    if name == "project_summary":
        return project_summary(source, now=NOW)
    if name == "find_runs":
        return find_runs(source, now=NOW, **args)
    return entity_evidence(source, now=NOW, **args)


def cli_read(argv: list[str]) -> str:
    from dlite.cli import build_parser

    args = build_parser().parse_args(argv)
    if args.command not in {"list-projects", "find-projects", "project-status", "project-coverage",
                            "list", "report", "project-summary", "find-runs", "recent-runs", "entity-evidence"}:
        raise ValueError("Expected a read command.")
    if (args.config_dir or getattr(args, "db_or_profile", None) or getattr(args, "output", None)
            or getattr(args, "include_private", False)
            or (getattr(args, "project_uid", None) is not None and args.project_uid not in ALLOWED)):
        raise ValueError("Only public fixture UIDs are available.")
    output = io.StringIO()
    with redirect_stdout(output):
        args.func(args)
    return output.getvalue()


def main(argv: list[str]) -> None:
    if not argv:
        print(RULE)
        print(json.dumps(TOOLS, separators=(",", ":")))
        return
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp, DLITE_HOME=tmp, CODEX_HOME=tmp):
        root = Path(tmp).resolve()
        seed_catalog(root, 100)
        prepare_agent_directory(root)
        if argv[0] == "cli":
            print(cli_read(argv[1:]).replace(str(root), "/fixture"), end="")
        else:
            name, payload = argv
            print(json.dumps(tool_read(root, name, json.loads(payload)), separators=(",", ":")))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except ValueError as exc:
        sys.exit(str(exc))
