"""Site names and login routing shared by preparation and status checks."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from dlite.tools.dlite_submit import HOSTS, SITES, site_id
from .run_evidence import catalog_machine_id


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
