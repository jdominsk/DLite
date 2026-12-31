"""Identity-preserving, read-only access to a DLite catalog."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .repository import ReadOnlyRepository
from .user_config import load_user_index, project_workspace, read_profile_identity, user_index_path


@dataclass(frozen=True)
class CatalogSource:
    database: Path
    project_uid: str | None
    profile: dict[str, Any]
    profile_path: Path | None = None
    registered_private: bool = False
    workspace: Path | None = None

    @contextmanager
    def open(self) -> Iterator[ReadOnlyRepository]:
        with ReadOnlyRepository(self.database) as repo:
            if self.project_uid is not None:
                repo.uses_project_scoping(self.project_uid)  # Validate before the legacy fallback.
            yield repo


def _registered_path(entry: dict, key: str) -> Path:
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip() or not Path(value).expanduser().is_absolute():
        raise ValueError(f"Registration requires an absolute project {key} path.")
    return Path(value).expanduser().resolve()


def resolve_catalog(
    path: str | Path | None = None, *, project_uid: str | None = None, config_dir: Path | None = None,
    profile_only: bool = False, allow_database_only_registration: bool = False,
) -> CatalogSource:
    """Resolve an explicit path or exact registered UID without guessing a project."""
    if (path is None) == (project_uid is None):
        raise ValueError("Supply a database path, a profile path or --project-uid UID.")
    if path is not None:
        requested = Path(path).expanduser()
        source = requested.resolve()
        if not profile_only and requested.suffix.lower() != ".json" and source.suffix.lower() != ".json":
            return CatalogSource(source, None, {})

    entries = [p for p in load_user_index(config_dir)["projects"] if isinstance(p, dict)]
    if project_uid is not None:
        matches = [p for p in entries if p.get("uid") == project_uid]
        if not project_uid.strip() or len(matches) != 1:
            raise ValueError(f"Expected exactly one registered project with UID {project_uid!r}.")
        if allow_database_only_registration and "profile" not in matches[0]:
            # Legacy job preparation supports an exact UID and an absolute database.
            return CatalogSource(_registered_path(matches[0], "database"), project_uid, {},
                                 registered_private=matches[0].get("visibility") == "private")
        source = _registered_path(matches[0], "profile")

    profile, database = read_profile_identity(source)
    uid = profile["project_uid"]
    if project_uid is not None and uid != project_uid:
        raise ValueError("The profile and registered project UID disagree.")
    # A profile can be used before registration. If registered, its identity
    # must also agree when reached by path (including via resolve-project).
    registrations = [p for p in entries if p.get("uid") == uid or (
        isinstance(p.get("profile"), str) and Path(p["profile"]).expanduser().resolve() == source
    )]
    workspace = None
    if registrations:
        if len(registrations) != 1:
            raise ValueError("Ambiguous project registration for this profile or UID.")
        entry = registrations[0]
        if (entry.get("uid") != uid or _registered_path(entry, "profile") != source
                or _registered_path(entry, "database") != database):
            raise ValueError("Project UID, profile or database differs from its registration.")
        if entry.get("workspace"):
            workspace = _registered_path(entry, "workspace")
    return CatalogSource(database, uid, profile, source,
                         registered_private=any(p.get("visibility") == "private" for p in registrations),
                         workspace=workspace)


def report_destination(
    source: CatalogSource, output: Path, *, config_dir: Path | None = None, allow_external: bool = False,
) -> Path:
    """Check the physical destination before creating any report files or directories."""
    destination = output.expanduser().resolve()
    if destination == source.database or (destination.exists() and destination.samefile(source.database)):
        raise ValueError("Report output would overwrite the source database.")
    if source.profile_path is None:
        return destination

    workspace = source.workspace or project_workspace(source.profile_path)
    external = not destination.is_relative_to(workspace)
    index = user_index_path(config_dir)
    protected = {source.profile_path, index.resolve(), index.with_name("campaigns.json").resolve()}
    for entry in load_user_index(config_dir)["projects"]:
        if not isinstance(entry, dict):
            continue
        for key in ("database", "profile", "workspace"):
            value = entry.get(key)
            if not isinstance(value, str) or not Path(value).expanduser().is_absolute():
                continue
            path = Path(value).expanduser().resolve()
            if key != "workspace":
                protected.add(path)
            elif (entry.get("uid") != source.project_uid and path.is_relative_to(workspace)
                  and destination.is_relative_to(path)):
                # A nested or shared workspace needs an explicit choice, too.
                external = True
    if destination.exists() and destination.stat().st_nlink > 1:
        raise ValueError("Report output would overwrite a file with multiple hard links.")
    # On a case-insensitive volume the spelling alone can miss an existing profile.
    if destination in protected or (destination.exists() and any(
            path.exists() and destination.samefile(path) for path in protected)):
        raise ValueError("Report output would overwrite a project profile, registry or database.")
    if external and not allow_external:
        raise ValueError(f"Report for {source.project_uid!r} would leave its workspace or enter another "
                         f"project at {destination}. Use --allow-external-output for an intentional export.")
    return destination
