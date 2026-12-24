"""Register a centrally prepared target with the site's installed DLite submission tool."""
import json
import re
import shlex
import subprocess

from dlite.core.job_preparation import PreparedJob
from dlite.core.hpc_sites import HOSTS
from dlite.menubar.remote_quota import LOGIN_PYTHON, SSH_OPTIONS, connection_options


def validate_batch_script(name: str) -> None:
    if name.casefold() == "submit.sh" or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,254}", name):
        raise ValueError("--batch-script needs a single batch filename such as job.pbs or job.slurm.")


def _submit_script(job: PreparedJob, batch_script: str) -> str:
    validate_batch_script(batch_script)
    option = "--pool-uid" if job.target_kind == "pool" else "--run-uid"
    identity = shlex.join([f"--machine={job.machine}", f"--scheduler={job.scheduler}",
                           f"--project-uid={job.project_uid}", f"{option}={job.target_uid}"])
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        'case "$0" in */*) CDPATH= cd -- "${0%/*}" ;; esac\n'
        f'exec python3 -B "$HOME/.dlite/bin/dlite_submit.py" {identity} -- "$@" {shlex.quote(batch_script)}\n'
    )


_REGISTER = """\
import json, os, runpy
try:
    prepare_target = runpy.run_path(os.path.expanduser("~/.dlite/bin/dlite_submit.py"))["prepare_target"]
except (FileNotFoundError, KeyError):
    raise SystemExit("Enable Job Tracking in DLite → Storage for this account, then retry.")
"""

# Streamed to the login host. Publish the finished script without replacing a concurrent writer.
_STAGE = """\
from pathlib import Path
import stat, tempfile

root = Path(identity[-1])
batch = root / batch_script
output = root / "submit.sh"
if not batch.is_file():
    raise ValueError(f"Batch file not found: {batch}")

def already_staged():
    try:
        info = output.lstat()
    except FileNotFoundError:
        return False
    if (stat.S_ISREG(info.st_mode) and info.st_size == len(content)
            and os.access(output, os.X_OK) and output.read_bytes() == content):
        return True
    raise ValueError(f"Refusing to replace existing {output}.")

exists = already_staged()
registered = prepare_target(identity, prepared_at)
if registered == prepared_at and not exists:
    with tempfile.NamedTemporaryFile(dir=root, prefix=".dlite-submit-") as tmp:
        tmp.write(content)
        tmp.flush()
        os.fchmod(tmp.fileno(), 0o700)
        try:
            os.link(tmp.name, output)
        except FileExistsError:
            if not already_staged():
                raise
"""


def register_site(job: PreparedJob, *, batch_script: str | None = None) -> str:
    host = job.host or HOSTS[job.machine]
    program = _REGISTER + f"identity = {job.identity!r}\nprepared_at = {job.prepared_at!r}\n"
    if batch_script is None:
        program += "registered = prepare_target(identity, prepared_at)\n"
    else:
        content = _submit_script(job, batch_script).encode("utf-8")
        program += f"batch_script = {batch_script!r}\ncontent = {content!r}\n" + _STAGE
    program += "print(json.dumps(registered))\n"
    try:
        reply = subprocess.run(
            ["/usr/bin/ssh", *(arg for arg in SSH_OPTIONS if arg != "-n"),
             *connection_options(host), host, LOGIN_PYTHON],
            input=program, text=True, capture_output=True, timeout=25, check=False)
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"Registration on {host} timed out.") from error
    if reply.returncode:
        detail = reply.stderr.strip().splitlines()[-1:] or ["No reply"]
        raise ValueError(f"Check the connection and ~/.dlite/bin/dlite_submit.py on {host}. {detail[0][:230]}")
    return json.loads(reply.stdout)
