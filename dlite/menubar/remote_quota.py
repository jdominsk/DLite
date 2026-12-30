"""Fetch storage quota metadata from a known HPC login host over SSH."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import subprocess
import sys

# In the app, dlite is beside this script. In a checkout it is two levels up.
if not __package__ and Path(__file__).resolve().parent.name == "menubar":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from dlite.core.hpc_sites import HOSTS, MACHINE_NAMES, QUOTA_ROUTES
from dlite.core.job_tracking import tracking_info


CONNECT_OPTIONS = ("-M", "-o", "ControlPath=~/.ssh/datamak-%C")
FALLBACK_CONTROL_PATH = CONNECT_OPTIONS[2]
SSH_OPTIONS = (
    "-n", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
    "-o", "ControlMaster=no", "-o", "StrictHostKeyChecking=yes",
    "-o", "UpdateHostKeys=no", "-o", "ClearAllForwardings=yes",
    "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
)
# Only the standard library is needed. Prefer the user's login Python,
# with the existing GX installation as a fallback for older login nodes.
LOGIN_PYTHON = (
    'for py in python3 python3.13 python3.12 python3.11 python3.10 python3.9 '
    '"$HOME/.conda/envs/gxenv/bin/python"; do '
    '"$py" -IB -c "import sqlite3,sys; sys.exit(sys.version_info < (3, 9))" 2>/dev/null '
    '&& exec "$py" -IB -; done; exit 127'
)
UNITS = {letter: 1024**power for power, letter in enumerate("BKMGTPE")}
HPSS_CHARGE = re.compile(r"(\S+) usage on HPSS charged to (\S+)")
SPACE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([BKMGTPE])(i?B)?\*?", re.IGNORECASE)
ALCF_ROW = re.compile(r"\s*(\S+)\s+(User|Project)\s+(\S+)\s+(\S+)\s+(\S+)\s+\S+\s*")


def storage_bytes(value: str) -> int | None:
    # ALCF's Lustre tools abbreviate binary units, e.g. '41G' or '1.65G*'.
    size = SPACE.fullmatch(value)
    if size is None:
        return 0 if value in {"0", "0*"} else None
    unit = size[2].upper()
    multiplier = 1000 ** "BKMGTPE".index(unit) if size[3] in {"B", "b"} else UNITS[unit]
    count = round(Decimal(size[1]) * multiplier)
    return count if count < 2**63 else None


def quota_row(scope: str, used: str, limit: str) -> dict | None:
    usage_bytes = storage_bytes(used)
    limit_bytes = storage_bytes(limit)
    if usage_bytes is None or limit_bytes is None:
        return None
    return {"scope": scope, "used_bytes": usage_bytes, "limit_bytes": limit_bytes}


def parse_alcf(stdout: str) -> list[dict]:
    quotas = {}
    for line in stdout.splitlines():
        match = ALCF_ROW.fullmatch(line)
        if match is None:
            continue
        name, quota_type, filesystem, used, limit = match.groups()
        scope_name = name
        if quota_type == "User":
            scope_name = "Home" if filesystem in {"/home", "/lus/agile"} else "User"
        scope = f"{scope_name} · {filesystem}"
        if scope not in quotas and (entry := quota_row(scope, used, limit)) is not None:
            quotas[scope] = entry
    return list(quotas.values())


def parse_nersc(stdout: str) -> list[dict]:
    filesystem_names = {"home": "Home", "pscratch": "SCRATCH"}
    quotas = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("|") or not line.endswith("|"):
            continue
        columns = [column.strip() for column in line[1:-1].split("|")]
        if len(columns) < 3:
            continue
        filesystem = columns[0]
        charge = HPSS_CHARGE.fullmatch(filesystem)
        if charge:
            account, project = charge.groups()
            scope = f"HPSS · {project} ({account})"
        elif filesystem in filesystem_names:
            scope = filesystem_names[filesystem]
        else:
            continue
        entry = quota_row(scope, columns[1], columns[2])
        if entry is not None and (not charge or entry["limit_bytes"] > 0):
            quotas.setdefault(scope, entry)
    return list(quotas.values())


QUOTA_READERS = {
    "alcf": ("LC_ALL=C myquota", parse_alcf),
    "alcf-projects": ("LC_ALL=C myquota; LC_ALL=C myprojectquotas", parse_alcf),
    "nersc": ("LC_ALL=C showquota; LC_ALL=C showquota --no-default-fs --hpss || :", parse_nersc),
}


def ssh(arguments: tuple[str, ...], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["/usr/bin/ssh", *SSH_OPTIONS, *arguments],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
        timeout=timeout, check=False, env={**os.environ, "LC_ALL": "C"},
    )


def _active_connection_options(host: str) -> tuple[str, ...] | None:
    """Find a reusable SSH master locally without opening a network connection."""
    for options in ((), ("-o", FALLBACK_CONTROL_PATH)):
        if ssh((*options, "-O", "check", host), timeout=3).returncode == 0:
            return options
    return None


def connection_options(host: str) -> tuple[str, ...]:
    return _active_connection_options(host) or ()


def connection_status(machine: str) -> dict:
    host = HOSTS[machine]
    label = MACHINE_NAMES[machine]
    response = {"ssh_host": host, "connect_args": [*CONNECT_OPTIONS, host]}
    try:
        options = _active_connection_options(host)
    except (OSError, subprocess.TimeoutExpired):
        return {**response, "state": "unavailable", "message": f"Could not check the {label} SSH connection."}
    if options is not None:
        return {**response, "state": "connected", "message": f"Connected to {label}."}
    return {**response, "state": "connect_required", "message": f"Connect to {label} to refresh project status."}


def connection_error(machine: str, stderr: str) -> tuple[str, str]:
    detail = stderr.lower()
    if "remote host identification has changed" in detail:
        return "unavailable", "The SSH host key changed. Verify the login host’s key before retrying."
    if any(phrase in detail for phrase in (
        "permission denied", "authentication failed", "authentication failures",
        "no supported authentication", "host key verification failed",
    )):
        message = "Connect in Terminal, then retry the quota refresh."
        if machine == "perlmutter":
            message += " Renew the NERSC SSH certificate with sshproxy if needed."
        return "connect_required", message
    diagnostic = next((line.strip() for line in reversed(stderr.splitlines()) if line.strip()), "")
    return "unavailable", diagnostic[:240] or "The SSH connection failed."


def refresh_quota(machine: str) -> dict:
    route = QUOTA_ROUTES.get(machine)
    if route is None:
        raise ValueError("Choose a supported quota site.")
    quota_command, parser = QUOTA_READERS[route]
    host = HOSTS[machine]
    response = {
        "state": "unavailable", "message": "", "ssh_host": host,
        "connect_args": [*CONNECT_OPTIONS, host], "quotas": [],
    }
    try:
        command = 'printf "DLITE_OWNER=%s\\n" "$(id -un)"; ' + quota_command
        connection = ssh((*connection_options(host), host, command), timeout=25)
    except subprocess.TimeoutExpired as error:
        # Perlmutter reports disk quotas first. Preserve any finished rows if
        # the HPSS request reaches the timeout.
        partial = error.stdout or b""
        output = partial.decode("utf-8", errors="replace") if route == "nersc" else ""
        response["message"] = "The SSH quota check timed out."
    except OSError as error:
        return {**response, "message": f"Could not run SSH: {error}"}
    else:
        if connection.returncode == 255:
            state, message = connection_error(machine, connection.stderr)
            return {**response, "state": state, "message": message}
        output = connection.stdout
    owner = next((line.partition("=")[2] for line in output.splitlines() if line.startswith("DLITE_OWNER=")), "")
    if info := tracking_info(machine, host, owner):
        response["tracking"] = info
    quotas = parser(output)
    if not quotas:
        return {**response, "message": response["message"] or "The login node did not return usable quota figures."}

    observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return {
        **response, "state": "ok", "message": "Storage quotas refreshed.",
        "observed_at": observed_at, "quotas": quotas,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--machine", required=True, choices=QUOTA_ROUTES)
    print(json.dumps(refresh_quota(parser.parse_args().machine)))


if __name__ == "__main__":
    main()
