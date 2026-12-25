"""Read the signed-in user's scheduler queue and retained jobs on a supported site."""

from dlite.core.hpc_sites import SITES

if __package__:
    from .folder_actions import _remote
else:  # Packaged Mac helper
    from folder_actions import _remote


def discover_jobs(machine: str) -> dict:
    """Read metadata only. Collection and local caching are separate operations."""
    if not isinstance(machine, str) or machine not in SITES:
        raise ValueError("Choose a supported machine for job status.")
    reader = {"pbs": "pbs_jobs", "slurm": "slurm_jobs"}[SITES[machine]]
    inventory = _remote(machine, "status_sync_history.py", f"print(json.dumps({reader}({machine!r})))")
    if (not isinstance(inventory, dict) or inventory.get("machine") != machine
            or not isinstance(inventory.get("owner"), str) or not inventory["owner"].strip()
            or not isinstance(inventory.get("checked_at"), str)
            or type(inventory.get("complete")) is not bool or not isinstance(inventory.get("jobs"), list)):
        raise ValueError(f"Unexpected scheduler response for {machine.capitalize()}.")
    return inventory
