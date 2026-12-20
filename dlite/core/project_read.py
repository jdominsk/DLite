"""Identity-preserving, read-only access to a DLite catalog."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .repository import ReadOnlyRepository
from .user_config import load_user_index, read_profile_identity


@dataclass(frozen=True)
class CatalogSource:
    database: Path
    project_uid: str | None
    profile: dict[str, Any]
    profile_path: Path | None = None
    registered_private: bool = False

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
) -> CatalogSource:
    """Resolve an explicit path or exact registered UID without guessing a project."""
    if (path is None) == (project_uid is None):
        raise ValueError("Supply a database path, a profile path or --project-uid UID.")
    if path is not None:
        requested = Path(path).expanduser()
        source = requested.resolve()
        if requested.suffix.lower() != ".json" and source.suffix.lower() != ".json":
            return CatalogSource(source, None, {})

    entries = [p for p in load_user_index(config_dir)["projects"] if isinstance(p, dict)]
    if project_uid is not None:
        matches = [p for p in entries if p.get("uid") == project_uid]
        if not project_uid.strip() or len(matches) != 1:
            raise ValueError(f"Expected exactly one registered project with UID {project_uid!r}.")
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
    if registrations:
        if len(registrations) != 1:
            raise ValueError("Ambiguous project registration for this profile or UID.")
        entry = registrations[0]
        if (entry.get("uid") != uid or _registered_path(entry, "profile") != source
                or _registered_path(entry, "database") != database):
            raise ValueError("Project UID, profile or database differs from its registration.")
    return CatalogSource(database, uid, profile, source,
                         registered_private=any(p.get("visibility") == "private" for p in registrations))
