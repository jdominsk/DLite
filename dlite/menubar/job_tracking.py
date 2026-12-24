"""Enable a bundled job recorder on one supported site, with account consent."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

from dlite.core.job_tracking import TrackingAccount
from dlite.tools import dlite_submit, install_recorder
from dlite.tools.dlite_submit import HOSTS

if __package__:
    from .remote_quota import LOGIN_PYTHON, SSH_OPTIONS, connection_options
else:
    from remote_quota import LOGIN_PYTHON, SSH_OPTIONS, connection_options


TRACKING_ACTIONS = ("tracking-check", "tracking-enable", "tracking-later", "tracking-update", "tracking-disable")


def _remote(host: str, program: str) -> dict:
    try:
        reply = subprocess.run(
            ["/usr/bin/ssh", *(arg for arg in SSH_OPTIONS if arg != "-n"),
             *connection_options(host), host, LOGIN_PYTHON],
            input=program, capture_output=True, text=True, timeout=35, check=False)
    except subprocess.TimeoutExpired as error:
        raise ValueError("The connection timed out. Check your login and retry.") from error
    if reply.returncode:
        raise ValueError(f"Connect to {host} in Terminal and retry job tracking setup.")
    try:
        result = json.loads(reply.stdout)
    except ValueError as error:
        raise ValueError("The login host returned an unreadable job tracking reply.") from error
    if not isinstance(result, dict):
        raise ValueError("Invalid job tracking reply.")
    if result.get("error"):
        raise ValueError(str(result["error"])[:280])
    return result


def _install(account: TrackingAccount):
    installer = Path(install_recorder.__file__).read_text(encoding="utf-8")
    source = Path(dlite_submit.__file__).read_text(encoding="utf-8")
    result = _remote(account.host, installer + f"""
import json, sqlite3
try:
    print(json.dumps(ensure_recorder({source!r}, {account.machine!r}, {account.owner!r})))
except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
    print(json.dumps({{"error": str(exc)}}))
""")
    if (result.get("state") not in ("installed", "updated", "current")
            or result.get("owner") != account.owner or result.get("machine") != account.machine):
        raise ValueError("Could not confirm the recorder on this account. Check the connection and retry.")


def run_tracking_action(action: str, config_dir, payload: dict) -> dict:
    """Checking or deferring never installs anything. Consent follows a confirmed install."""
    machine = payload.get("machine") if isinstance(payload, dict) else None
    if not isinstance(machine, str) or machine not in HOSTS or action not in TRACKING_ACTIONS:
        raise ValueError("Choose a supported HPC site and job tracking action.")
    host = payload.get("host") or HOSTS[machine]
    owner = payload.get("owner", "")
    try:
        if action == "tracking-check":
            host = HOSTS[machine]
            identity = _remote(host, "import json, os, pwd\nprint(json.dumps(dict(owner=pwd.getpwuid(os.getuid()).pw_name)))\n")
            owner = identity.get("owner")
        account = TrackingAccount(machine, host, owner)
        current = account.status(config_dir)
        if action == "tracking-check":
            return current
        if action == "tracking-later":
            if current["state"] == "offer":
                account.remember(config_dir, enabled=False)
            return account.status(config_dir)
        if action == "tracking-disable":
            account.remember(config_dir, enabled=False)
            return account.response("later", "Automatic updates stopped. The recorder and data remain on the site.")
        if action == "tracking-update" and current["state"] != "update":
            return current
        _install(account)
        account.remember(config_dir, enabled=True)
        return account.status(config_dir)
    except (ValueError, OSError) as error:
        return dict(machine=machine, host=host, owner=owner or "", state="unavailable", message=str(error))
