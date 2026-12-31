"""Local DLite diagnostics. Messages can be shared without catalog paths or identifiers."""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path
from typing import Literal, TypedDict

from dlite import __version__

from .agent_read import project_summary
from .entity_evidence import entity_evidence
from .project_read import resolve_catalog
from .user_config import load_user_index


class Check(TypedDict):
    key: str
    state: Literal["ok", "attention", "unknown"]
    message: str
    action: str


class Diagnosis(TypedDict):
    state: Literal["ok", "attention"]
    live_checked: bool
    checks: list[Check]


def _check(key: str, state: Literal["ok", "attention", "unknown"], message: str, action: str = "") -> Check:
    return {"key": key, "state": state, "message": message, "action": action}


def _installation(checkout: Path | None, workspace: Path | None) -> list[Check]:
    root = checkout or Path(__file__).resolve().parents[2]
    configured = os.environ.get("DLITE_ROOT") or os.environ.get("DATAMAK_LITE_ROOT")
    runtime = f"DLite {__version__} with Python {sys.version_info.major}.{sys.version_info.minor}."
    checks = []
    if configured and Path(configured).expanduser().resolve() != root.resolve():
        checks.append(_check("installation", "attention", runtime + " The configured checkout differs.",
                             "Confirm which checkout the app and assistant should use."))
    elif not (root / "dlite/cli.py").is_file():
        checks.append(_check("installation", "attention", runtime + " The DLite checkout could not be found.",
                             "Ask the assistant to locate the existing DLite checkout."))
    elif not (root / "dlite/core/doctor.py").is_file():
        checks.append(_check("installation", "attention",
                             runtime + " The local checkout has the CLI but lacks the newer diagnostic. "
                             "The app can still check your project.",
                             "Ask your assistant to update the existing DLite checkout and shared skills, "
                             "preserve local changes and personal instructions, then run doctor again."))
    else:
        checks.append(_check("installation", "ok", runtime))

    skills = root / "skills"
    if all((skills / path).is_file() for path in (
        "dlite/SKILL.md", "dlite/references/maintenance.md", "dlite/references/pools.md",
        "dlite/references/literature.md", "dlite-audit/SKILL.md", "dlite-audit/scripts/audit.py",
        "dlite-audit/references/evidence.md", "dlite-audit/references/reconciliation.md",
    )):
        checks.append(_check("guides", "ok", "The checkout contains the DLite and audit guides."))
    else:
        checks.append(_check("guides", "attention", "Some shared skill files are missing.",
                             "Check the DLite checkout before updating the skills."))

    home = Path.home()
    roots = [Path(os.environ.get("CODEX_HOME") or home / ".codex").expanduser() / "skills"]
    for base in (home, workspace):
        if base:
            roots.extend((base / ".agents/skills", base / ".claude/skills"))
    found = [name for name in ("dlite", "dlite-audit") if any((p / name / "SKILL.md").is_file() for p in roots)]
    if len(found) == 2:
        checks.append(_check("skills", "ok", "Found both assistant skill files.",
                             "Confirm in the assistant which skills are loaded."))
    elif found:
        checks.append(_check("skills", "unknown", f"Only {found[0]} was found in standard assistant locations.",
                             "Ask the assistant to check both skill entries and any personal instructions."))
    else:
        checks.append(_check("skills", "unknown", "No DLite skill found in standard assistant locations.",
                             "Ask the assistant to check its active skill location and follow the setup guide."))
    return checks


def _project_checks(uid: str, config: Path | None, entity: str | None) -> list[Check]:
    try:
        source = resolve_catalog(project_uid=uid, config_dir=config)
    except (OSError, ValueError, RuntimeError):
        return [_check("registration", "attention", "The registered profile is unavailable or inconsistent.",
                       "Confirm the project folder, profile and catalog before refreshing. Preserve the existing database.")]
    if source.registered_private or source.profile.get("visibility") == "private":
        return [_check("catalog", "unknown", "Private projects are excluded from these diagnostics.")]

    checks = [_check("registration", "ok", "The project ID, profile and registered database agree.")]
    try:
        if entity is None:
            summary = project_summary(source)
            total = summary["simulations"]
            count = "one simulation" if total == 1 else f"{total} simulations"
            checks.append(_check("catalog", "ok", f"The catalog is readable and contains {count}."))
            if not total:
                return checks
            latest = summary["observations"]["newest"]
            stale = summary["activity"]["stale"]
        else:
            evidence = entity_evidence(source, entity, "restart")
            checks.append(_check("catalog", "ok", "The selected record is in this project."))
            latest = evidence["observed_at"]
            stale = int(evidence["stale"])
            if evidence["checkpoint_path"]:
                checks.append(_check("restart", "unknown", "A checkpoint path is recorded. The file was not checked.",
                                     "Verify the specific file before relying on it for a restart."))
    except FileNotFoundError:
        return checks + [_check("catalog", "attention", "The registered catalog file is missing.",
                               "Reconnect its storage or locate the original database before making changes.")]
    except (OSError, sqlite3.Error):
        return checks + [_check("catalog", "attention", "DLite could not read the catalog.",
                               "Check local access and retry. Keep the original file if the problem persists.")]
    except (KeyError, ValueError):
        return checks + [_check("catalog", "attention", "The selected record could not be verified in this project.",
                               "Check the project and record IDs before importing or repairing anything.")]

    message = f"Latest recorded observation at {latest}." if latest else "No observation time is recorded."
    if stale:
        note = "One active record needs" if stale == 1 else f"{stale} active records need"
        checks.append(_check("observations", "attention", f"{message} {note} a new check.",
                             "Check the affected runs before assuming they are still active."))
    else:
        checks.append(_check("observations", "ok" if latest else "unknown", message))
    return checks


def diagnose(project_uid: str | None = None, *, config_dir: Path | None = None, checkout: Path | None = None,
             entity: str | None = None, sign_in_required: bool = False) -> Diagnosis:
    """Inspect local evidence only. The app may supply a previous connection result."""
    if entity is not None and not project_uid:
        raise ValueError("Choose a project with --project-uid before checking a record.")
    workspace = None
    try:
        entries = load_user_index(config_dir)["projects"]
        if any(not isinstance(p, dict) or not isinstance(p.get("uid"), str) or not p["uid"].strip()
               for p in entries):
            raise ValueError("Invalid project registration.")
    except (OSError, ValueError):
        checks = [_check("registry", "attention", "The local project index could not be read.",
                         "Check the configured DLite home and preserve the existing index.")]
    else:
        matches = [entry for entry in entries if entry["uid"] == project_uid]
        if not entries:
            checks = [_check("registry", "attention", "No projects are registered here.",
                             "Check the DLite home and connect an existing project or set up your first project.")]
        elif project_uid is None:
            checks = [_check("registry", "ok", "The project index is readable.",
                             "Choose a project with --project-uid to check its catalog.")]
        elif len(matches) != 1:
            checks = [_check("registration", "attention", "The project ID is missing or has duplicate registrations.",
                             "Use find-projects to confirm the exact ID and folder before proceeding.")]
        else:
            checks = _project_checks(project_uid, config_dir, entity)
            path = matches[0].get("workspace")
            if isinstance(path, str) and Path(path).is_absolute() and checks[0]["state"] == "ok":
                workspace = Path(path)
    try:
        checks = _installation(checkout, workspace) + checks
    except (OSError, ValueError, RuntimeError):
        checks.insert(0, _check("installation", "attention", "The DLite installation could not be checked.",
                                "Ask the assistant to verify the checkout and skill locations."))
    if sign_in_required:
        checks.append(_check("connection", "attention", "A previous status check requested sign-in.",
                             "Use Connect to sign in, then retry the status check."))
    else:
        checks.append(_check("connection", "unknown", "No remote connection was attempted."))
    return {"state": "attention" if any(c["state"] == "attention" for c in checks) else "ok",
            "live_checked": False, "checks": checks}
