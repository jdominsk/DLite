"""Dashboard adapters for scheduler history and explicit recovery actions."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

from dlite.core.folder_recovery import apply_folder, inspect_folders
from dlite.core.hpc_history import SLURM_STARTED_STATES, history_cursor, list_folders, review_folders, save_history
from dlite.core.hpc_sites import HOSTS, SITES

if __package__:
    from .remote_quota import LOGIN_PYTHON, SSH_OPTIONS, connection_options
else:
    from remote_quota import LOGIN_PYTHON, SSH_OPTIONS, connection_options


FOLDER_ACTIONS = ("folder-list", "folder-discover", "folder-review", "folder-inspect", "folder-apply")
# The historically named Polaris reader handles both PBS sites.
SCHEDULER_READERS = {"pbs": "polaris", "slurm": "slurm"}


def history_source(machine):
    """The same scheduler-specific program serves explicit checks and the hourly batch."""
    scheduler = SITES[machine]
    reader = f"status_sync_{SCHEDULER_READERS[scheduler]}.py"
    parts = [Path(__file__).with_name(reader).read_text(encoding="utf-8")]
    if scheduler == "slurm":
        parts.append(f"SLURM_STARTED_STATES = {sorted(SLURM_STARTED_STATES)!r}")
    parts.append(Path(__file__).with_name("status_sync_history.py").read_text(encoding="utf-8"))
    return "\n".join(parts)


def _remote(machine, reader, request):
    host = HOSTS[machine]
    label = machine.capitalize()
    options = [arg for arg in SSH_OPTIONS if arg != "-n"]
    source = (history_source(machine) if reader == "status_sync_history.py"
              else Path(__file__).with_name(reader).read_text(encoding="utf-8"))
    try:
        reply = subprocess.run(
            ["/usr/bin/ssh", *options, *connection_options(host), host, LOGIN_PYTHON],
            input=source + "\n" + request + "\n", capture_output=True, text=True, errors="replace",
            timeout=45, check=False, env={**os.environ, "LC_ALL": "C"})
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"{label} timed out. The previous history is still available.") from error
    if reply.returncode == 255:
        raise ValueError(f"Connect to {label} in Terminal and try again.")
    if reply.returncode:
        raise ValueError(f"The {label} login node could not complete this check.")
    return json.loads(reply.stdout)


def _inspect(machine: str, owner: str, paths: list[str]) -> list[dict]:
    result = _remote(machine, "folder_inspection.py", f"""
import os, pwd
_INSPECTION_HOSTS = {HOSTS!r}
if pwd.getpwuid(os.getuid()).pw_name != {owner!r}:
    print('null')
else:
    print(json.dumps([dict(root=path, **inspect_folder(path, {machine!r}, {SITES[machine]!r})) for path in {paths!r}]))
""")
    if result is None:
        raise ValueError(f"The {machine.capitalize()} account changed. Check history again before inspecting.")
    return result


def discover_history(machine, cursor=None):
    """Fetch metadata only. Saving this result is a separate local operation."""
    if not isinstance(machine, str) or machine not in SITES:
        raise ValueError("Choose a supported machine for history.")
    inventory = _remote(machine, "status_sync_history.py",
                        f"print(json.dumps(collect_history({machine!r}, {SITES[machine]!r}, cursor={cursor!r})))")
    if not isinstance(inventory, dict) or inventory.get("machine") != machine:
        raise ValueError(f"Unexpected history source for {machine.capitalize()}.")
    return inventory


def run_folder_action(action: str, config_dir, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Expected a folder action.")
    if action == "folder-list":
        return list_folders(config_dir)
    if action == "folder-discover" and set(payload) == {"machine"}:
        machine = payload["machine"]
        cursor = (history_cursor(config_dir, machine) if isinstance(machine, str) and SITES.get(machine) == "slurm"
                  else None)
        save_history(config_dir, discover_history(machine, cursor))
        return list_folders(config_dir)
    if action == "folder-review":
        return review_folders(config_dir, payload.get("ids"), payload.get("decision"))
    if action == "folder-inspect":
        return inspect_folders(config_dir, payload.get("ids"), _inspect)
    if action == "folder-apply":
        return apply_folder(config_dir, payload.get("id"), payload.get("token"), payload.get("project_uid"))
    raise ValueError("Unsupported folder action or machine.")
