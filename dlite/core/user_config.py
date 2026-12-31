from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .project_metadata import normalize_project_fields


USER_CONFIG_SCHEMA_VERSION = 1
DLITE_HOME_ENV = "DLITE_HOME"
DATAMAK_HOME_ENV = "DATAMAK_HOME"
INDEX_FILENAME = "projects.json"
WORKSPACE_PROJECT_DIR = ".DLite"
LEGACY_WORKSPACE_PROJECT_DIR = ".datamak_lite"
WORKSPACE_PROJECT_DIRS = (WORKSPACE_PROJECT_DIR, LEGACY_WORKSPACE_PROJECT_DIR)


def default_config_dir() -> Path:
    """Choose one home for all stores without creating or moving any files."""
    configured = os.environ.get(DLITE_HOME_ENV) or os.environ.get(DATAMAK_HOME_ENV)
    if configured:
        return Path(configured).expanduser()
    preferred = Path.home() / ".dlite"
    legacy = Path.home() / ".datamak"
    if not legacy.is_dir():
        return preferred
    # An empty new directory must not hide an existing project registry.
    for folder in (preferred, legacy):
        if (folder / INDEX_FILENAME).is_file() or (folder / "campaigns.json").is_file():
            return folder
    return preferred if preferred.is_dir() and any(preferred.iterdir()) else legacy


def user_index_path(config_dir: str | Path | None = None) -> Path:
    return _config_dir(config_dir) / INDEX_FILENAME


def load_user_index(config_dir: str | Path | None = None) -> dict[str, Any]:
    path = user_index_path(config_dir)
    if not path.exists():
        path = path.with_name("campaigns.json")
    if not path.exists():
        return {"schema_version": USER_CONFIG_SCHEMA_VERSION, "projects": []}
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid DLite user project index: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"DLite user project index root must be an object: {path}")
    version = data.get("schema_version")
    if version != USER_CONFIG_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported DLite user project index schema_version={version!r}; "
            f"expected {USER_CONFIG_SCHEMA_VERSION}: {path}"
        )
    legacy_projects = data.pop("campaigns", [])
    projects = data.get("projects", legacy_projects)
    if not isinstance(projects, list):
        raise ValueError(f"DLite user project index field 'projects' must be a list: {path}")
    if "default_campaign_uid" in data:
        data.setdefault("default_project_uid", data.pop("default_campaign_uid"))
    data["projects"] = [normalize_project_fields(item) if isinstance(item, dict) else item for item in projects]
    return data


def save_user_index(index: dict[str, Any], config_dir: str | Path | None = None) -> Path:
    path = user_index_path(config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(index, indent=2, sort_keys=True) + "\n"
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(payload)
    tmp_path.replace(path)
    return path


def list_registered_projects(config_dir: str | Path | None = None) -> list[dict[str, Any]]:
    index = load_user_index(config_dir)
    projects = index.get("projects", [])
    return sorted((dict(item) for item in projects), key=lambda item: (item.get("name", ""), item.get("uid", "")))


def private_registration(entry: dict[str, Any]) -> bool:
    """The profile may have become private since its last registration."""
    if entry.get("visibility") == "private":
        return True
    profile = entry.get("profile")
    if not isinstance(profile, str) or not profile:
        return False
    try:
        return _load_profile(Path(profile).expanduser()).get("visibility") == "private"
    except (OSError, ValueError):
        # Keep offline registrations discoverable using the stored visibility.
        return False


def locate_project_profile(path: Path, *, project_dir: str | None = None) -> Path:
    """Accept a profile path or find the sole profile in a workspace."""
    path = path.expanduser()
    if not path.is_dir():
        if project_dir is not None:
            raise ValueError("--project-dir requires a workspace directory as the argument.")
        return path
    if project_dir is not None and (Path(project_dir).name != project_dir or project_dir in {"", ".", ".."}):
        raise ValueError("--project-dir must be a directory name within the workspace.")

    profiles = []
    for directory in (project_dir,) if project_dir else WORKSPACE_PROJECT_DIRS:
        root = path / directory
        for folder in (root, root / "projects", root / "campaigns"):
            for candidate in sorted(folder.glob("*.json")):
                if not candidate.is_file():
                    continue
                try:
                    profile = _load_profile(candidate)
                except ValueError:
                    if candidate.name == "project_profile.json":
                        raise
                    continue
                if "project_uid" in profile and "database" in profile:
                    profiles.append(candidate)
    if not profiles:
        destination = path / (project_dir or WORKSPACE_PROJECT_DIR) / "project_profile.json"
        raise ValueError(f"No project profile was found in {path}. Pass its path or create {destination}.")
    if len(profiles) > 1:
        matches = "\n  ".join(str(profile) for profile in profiles)
        raise ValueError(f"Multiple profiles found. Pass the desired profile path or use --project-dir.\n  {matches}")
    return profiles[0]


def read_profile_identity(profile_file: Path) -> tuple[dict[str, Any], Path]:
    """Read the project and database from the same version of a profile."""
    profile_file = profile_file.expanduser().resolve()
    profile = _load_profile(profile_file)
    _required_string(profile, "project_uid", profile_file)
    database = _required_string(profile, "database", profile_file)
    return profile, _resolve_profile_path(database, profile_file.parent)


def register_project_profile(
    profile_path: str | Path,
    *,
    config_dir: str | Path | None = None,
    workspace: str | Path | None = None,
    set_default: bool = False,
    note: str = "",
) -> dict[str, Any]:
    """Register one project profile in the machine-level Datamak index."""
    profile_file = Path(profile_path).expanduser().resolve()
    profile, database = read_profile_identity(profile_file)
    project_uid = profile["project_uid"]
    project_name = str(profile.get("project_name") or project_uid)
    now = _now_iso()

    index = load_user_index(config_dir)
    projects = [item for item in index.get("projects", []) if isinstance(item, dict)]
    existing = next((item for item in projects if item.get("uid") == project_uid), None)
    registered_at = str(existing.get("registered_at")) if existing and existing.get("registered_at") else now

    entry = {
        "uid": project_uid,
        "name": project_name,
        "project_type": str(profile.get("project_type") or ""),
        "profile": str(profile_file),
        "database": str(database),
        "workspace": str(project_workspace(profile_file, workspace)),
        "overview": str(profile.get("overview") or ""),
        "local_only": bool(profile.get("local_only", False)),
        "packet_roots": [
            str(_resolve_profile_path(value, profile_file.parent))
            for value in _string_list(profile, "packet_roots", profile_file)
        ],
        "source_catalogs": [
            str(_resolve_profile_path(value, profile_file.parent))
            for value in _string_list(profile, "source_catalogs", profile_file)
        ],
        "note": note,
        "registered_at": registered_at,
        "updated_at": now,
    }
    for key in ("activity_kind", "visibility", "privacy_note"):
        if isinstance(profile.get(key), str) and profile[key]:
            entry[key] = profile[key]
    projects = [item for item in projects if item.get("uid") != project_uid]
    projects.append(entry)
    index["schema_version"] = USER_CONFIG_SCHEMA_VERSION
    index["projects"] = sorted(projects, key=lambda item: (str(item.get("name", "")), str(item.get("uid", ""))))
    if set_default or not index.get("default_project_uid"):
        index["default_project_uid"] = project_uid
    save_user_index(index, config_dir)
    return entry


def project_folder(entry: dict[str, Any]) -> str:
    """Give a short local label for disambiguation without exposing a full path."""
    workspace, profile = entry.get("workspace"), entry.get("profile")
    if isinstance(workspace, str) and workspace:
        return Path(workspace).name
    if isinstance(profile, str) and profile:
        return Path(profile).parent.name
    return ""


def resolve_registered_project(
    selector: str | None = None,
    *,
    config_dir: str | Path | None = None,
    discovery: bool = False,
) -> dict[str, Any]:
    """Resolve a project by uid, name, profile stem, or the configured default."""
    index = load_user_index(config_dir)
    projects = [item for item in index.get("projects", []) if isinstance(item, dict)]
    if not projects:
        raise ValueError(f"No Datamak projects are registered in {user_index_path(config_dir)}")

    key = selector or index.get("default_project_uid")
    if not isinstance(key, str) or not key:
        raise ValueError("No project selector was provided and no default project is configured")

    exact = [item for item in projects if item.get("uid") == key]
    if not exact:
        exact = [item for item in projects if item.get("name") == key]
    if not exact:
        exact = [
            item
            for item in projects
            if Path(str(item.get("profile", ""))).stem == key
        ]
    if discovery and any(item.get("uid") != selector and private_registration(item) for item in exact):
        raise ValueError("Use an explicit project UID for this lookup.")
    if len(exact) == 1:
        return dict(exact[0])
    if len(exact) > 1:
        matches = ", ".join(f"{item.get('uid')} ({folder})" if (folder := project_folder(item))
                            else str(item.get("uid")) for item in exact)
        raise ValueError(f"Project selector {key!r} is ambiguous: {matches}. Choose the exact project UID.")
    raise ValueError(f"Project selector {key!r} was not found in {user_index_path(config_dir)}")


def format_projects(projects: list[dict[str, Any]]) -> str:
    if not projects:
        return "No Datamak projects are registered.\n"
    lines = []
    for item in projects:
        uid = str(item.get("uid", ""))
        name = str(item.get("name", ""))
        profile = str(item.get("profile", ""))
        database = str(item.get("database", ""))
        lines.append(f"{uid:32s} {name}")
        lines.append(f"{'':32s} profile:  {profile}")
        lines.append(f"{'':32s} database: {database}")
    return "\n".join(lines) + "\n"


def _config_dir(config_dir: str | Path | None) -> Path:
    return Path(config_dir).expanduser() if config_dir is not None else default_config_dir()


def _load_profile(profile_file: Path) -> dict[str, Any]:
    try:
        data = json.loads(profile_file.read_text())
    except FileNotFoundError as exc:
        raise ValueError(f"Project profile does not exist: {profile_file}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid project profile JSON: {profile_file}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Project profile root must be an object: {profile_file}")
    return normalize_project_fields(data)


def _required_string(profile: dict[str, Any], key: str, profile_file: Path) -> str:
    value = profile.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Project profile must define string field {key!r}: {profile_file}")
    return value


def _string_list(profile: dict[str, Any], key: str, profile_file: Path) -> list[str]:
    value = profile.get(key, [])
    if value in (None, ""):
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    raise ValueError(f"Project profile field {key!r} must be a string or list of strings: {profile_file}")


def _resolve_profile_path(path: str, base_dir: Path) -> Path:
    expanded = Path(path).expanduser()
    if expanded.is_absolute():
        return expanded.resolve()
    return (base_dir / expanded).resolve()


def project_workspace(profile_file: Path, workspace: str | Path | None = None) -> Path:
    if workspace is not None:
        return Path(workspace).expanduser().resolve()
    for parent in profile_file.parents:
        if parent.name in WORKSPACE_PROJECT_DIRS:
            return parent.parent.resolve()
    for parent in profile_file.parents:
        if (parent / ".git").exists() or (parent / "AGENTS.md").exists():
            return parent.resolve()
    return profile_file.parent.resolve()


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
