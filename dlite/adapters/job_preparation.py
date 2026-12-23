"""Register a centrally prepared target with the site's installed DLite submission tool."""
import json
import subprocess

from dlite.core.job_preparation import PreparedJob
from dlite.menubar.remote_quota import HOSTS, SSH_OPTIONS, connection_options


def register_site(job: PreparedJob) -> str:
    host = HOSTS[job.machine]
    identity = (job.machine, job.scheduler, job.project_uid, job.target_uid, job.target_kind, job.root)
    program = (
        "import json, os, runpy\n"
        "tool = runpy.run_path(os.path.expanduser('~/.dlite/bin/dlite_submit.py'))\n"
        f"print(json.dumps(tool['prepare_target']({identity!r}, {job.prepared_at!r})))\n"
    )
    try:
        reply = subprocess.run(
            ["/usr/bin/ssh", *(arg for arg in SSH_OPTIONS if arg != "-n"),
             *connection_options(host), host, "python3 -IB -"],
            input=program, text=True, capture_output=True, timeout=25, check=False)
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"Registration on {host} timed out.") from error
    if reply.returncode:
        detail = reply.stderr.strip().splitlines()[-1:] or ["No reply"]
        raise ValueError(f"Check the connection and ~/.dlite/bin/dlite_submit.py on {host}. {detail[0][:230]}")
    return json.loads(reply.stdout)
