"""Catalog locations and managed HPC services. Display names alone grant no services."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any
from urllib.parse import urlsplit

from dlite.tools.dlite_submit import SITE_PROFILES, site_id


@dataclass(frozen=True)
class Site:
    name: str
    scheduler: str | None = None
    login: str | None = None
    status_source: str | None = None
    quota_route: str | None = None
    aliases: tuple[str, ...] = ()
    path_hints: tuple[str, ...] = ()


# The login-node recorder owns the scheduler and exact host for each managed site.
# Additional catalog names remain searchable without opting into site operations.
CATALOG = {
    "aurora": Site("Aurora", *SITE_PROFILES["aurora"], status_source="aurora", quota_route="alcf-projects"),
    "polaris": Site("Polaris", *SITE_PROFILES["polaris"], status_source="polaris", quota_route="alcf"),
    "perlmutter": Site("Perlmutter", *SITE_PROFILES["perlmutter"], status_source="database",
                       quota_route="nersc", path_hints=("/pscratch/", "/global/")),
    "frontier": Site("Frontier", aliases=("frontier.olcf.ornl.gov",)),
    "flux": Site("Flux", aliases=("flux.pppl.gov",)),
    "laptop": Site("Laptop"),
}

# Keep the scheduler and host maps plain. The remote readers receive their repr.
SITES = {key: site.scheduler for key, site in CATALOG.items() if site.scheduler}
HOSTS = {key: site.login for key, site in CATALOG.items() if site.login}
MACHINE_NAMES = {key: site.name for key, site in CATALOG.items()}
STATUS_MACHINES = {site.status_source: key for key, site in CATALOG.items() if site.status_source}
QUOTA_ROUTES = {key: site.quota_route for key, site in CATALOG.items() if site.quota_route}
CATALOG_ALIASES = {
    **{host: site for site, host in HOSTS.items()},
    **{alias: key for key, site in CATALOG.items() for alias in site.aliases},
}


def machine_id(value: Any) -> str | None:
    """Preserve the narrower legacy rules for activity and archive checks."""
    if not isinstance(value, str):
        return None
    host = value.rsplit("@", 1)[-1].strip().lower().split(".", 1)[0]
    return host if host in SITES or host == "frontier" else None


def catalog_machine_id(value: Any) -> str | None:
    """Collapse exact aliases only. Unrelated hosts often share the same first DNS label."""
    if not isinstance(value, str):
        return None
    host = value.strip().rsplit("@", 1)[-1].lower().removesuffix(".")
    if host in {"local", "localhost", "localhost.localdomain", "unknown", "none", "null", "0.0.0.0"}:
        return None
    if host.startswith("127.") or host.endswith(".localhost"):
        return None
    if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?", label) for label in host.split(".")):
        return None
    return CATALOG_ALIASES.get(host, host)


def path_machine(path: str) -> str | None:
    """Recognize distinctive remote roots only when no explicit machine is present."""
    return next((key for key, site in CATALOG.items() if path.startswith(site.path_hints)), None)


def login_host(row, info: dict, machine: str) -> str | None:
    """Resolve a recorded destination, keeping an explicit SSH account or alias."""
    host = info.get("ssh_host") or info.get("remote_host")
    if not host:
        path = info.get("remote_path") or info.get("remote_root") or row["path"]
        if isinstance(path, str) and path.startswith("ssh://"):
            host = urlsplit(path).netloc
        elif isinstance(path, str) and (match := re.fullmatch(r"([^/]+):/.*", path)):
            host = match[1]
        else:
            host = next((info[key] for key in ("target_machine", "machine", "host", "source_host")
                         if catalog_machine_id(info.get(key)) == machine), None)
    if not host:
        return None
    if (not isinstance(host, str) or not catalog_machine_id(host)
            or not re.fullmatch(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9][a-zA-Z0-9._-]*", host)):
        raise ValueError("The recorded SSH destination is invalid.")
    known_site = site_id(host)
    if known_site and known_site != machine:
        raise ValueError("The recorded SSH destination names a different site.")
    if host.lower() == machine or host.lower().rstrip(".") == HOSTS.get(machine):
        return None
    return host
