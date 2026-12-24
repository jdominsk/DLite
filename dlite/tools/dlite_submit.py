#!/usr/bin/env python3
"""Submit once from a target registered by DLite prepare-job and record the accepted ID.

    python3 -B ~/.dlite/bin/dlite_submit.py -- -W depend=afterok:123.server batch.pbs
    python3 -B ~/.dlite/bin/dlite_submit.py --machine perlmutter --project-uid P --run-uid R -- job.sh
    python3 -B ~/.dlite/bin/dlite_submit.py --record-job 123.server --submitted-at 2026-12-22T15:00:00Z

Copy this file alone to the login host. Only Python 3.6+ is required.
"""
import argparse
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

# The Mac imports these definitions too. Keep this installed helper self-contained.
SITE_PROFILES = {
    "aurora": ("pbs", "aurora.alcf.anl.gov"),
    "polaris": ("pbs", "polaris.alcf.anl.gov"),
    "perlmutter": ("slurm", "perlmutter.nersc.gov"),
}
SITES = {name: profile[0] for name, profile in SITE_PROFILES.items()}
HOSTS = {name: profile[1] for name, profile in SITE_PROFILES.items()}


def site_id(value):
    """Recognize only the configured short names and exact login hosts."""
    if not isinstance(value, str) or not re.fullmatch(r"(?:[\w.-]+@)?[\w.-]+", value.strip()):
        return None
    host = value.strip().rsplit("@", 1)[-1].lower()
    if host.endswith("."):
        host = host[:-1]
    return next((site for site, fqdn in HOSTS.items() if host in (site, fqdn)), None)


def machine_name(value):
    site = site_id(value)
    if site is None:
        raise ValueError(f"unsupported machine {value}")
    return site


def _site_marker(info):
    # Legacy packets can use "machine" for the experimental device.
    target, machine = info.get("target_machine"), info.get("machine")
    if target and site_id(machine) and site_id(target) != site_id(machine):
        raise ValueError("conflicting machine values")
    return target or machine


SCHEMA = """CREATE TABLE IF NOT EXISTS submissions (
    machine TEXT, scheduler TEXT, project_uid TEXT, target_uid TEXT, target_kind TEXT,
    root TEXT, job_id TEXT, submitted_at TEXT, dependency TEXT, nodes INTEGER, walltime TEXT,
    PRIMARY KEY(machine, scheduler, job_id)
)"""
PREPARATION_SCHEMA = """CREATE TABLE IF NOT EXISTS prepared_jobs (
    machine TEXT NOT NULL, scheduler TEXT NOT NULL, project_uid TEXT NOT NULL,
    target_kind TEXT NOT NULL, target_uid TEXT NOT NULL, root TEXT NOT NULL, prepared_at TEXT NOT NULL,
    PRIMARY KEY(machine, scheduler, project_uid, target_kind, target_uid)
)"""


def operations_path():
    home = Path(os.environ.get("DLITE_HOME") or "~/.dlite").expanduser()
    return (home / "operations.sqlite").absolute()


def _preparation(db, identity):
    machine, scheduler, project, uid, kind, root = identity
    row = db.execute("""SELECT root, prepared_at FROM prepared_jobs
        WHERE machine=? AND scheduler=? AND project_uid=? AND target_kind=? AND target_uid=?""",
                     (machine, scheduler, project, kind, uid)).fetchone()
    if not row:
        return None
    if os.path.realpath(row[0]) != os.path.realpath(root):
        raise ValueError(f"{kind} {uid} was registered with a different root: {row[0]}")
    return row


def prepare_target(identity, prepared_at):
    """Register a centrally prepared target on the login host, idempotently."""
    machine, scheduler, project, uid, kind, root = identity
    if (not all(isinstance(v, str) and v.strip() for v in identity)
            or SITES.get(machine) != scheduler or kind not in ("pool", "simulation")
            or not os.path.isabs(root) or "\0" in root):
        raise ValueError("Invalid DLite preparation identity.")
    if not isinstance(prepared_at, str):
        raise ValueError("Preparation requires a UTC timestamp.")
    stamp = utc_stamp(prepared_at, "Preparation")
    path = operations_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(path))) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(SCHEMA)
        db.execute(PREPARATION_SCHEMA)
        db.execute("""INSERT OR IGNORE INTO prepared_jobs
            (machine, scheduler, project_uid, target_kind, target_uid, root, prepared_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)""", (machine, scheduler, project, kind, uid, root, stamp))
        return _preparation(db, identity)[1]


def require_preparation(identity, directory):
    """Check the actual submission directory, including when a copied marker names an old pool."""
    path = operations_path()
    if os.path.realpath(str(directory)) != os.path.realpath(identity[-1]):
        raise ValueError("Submission directory differs from the pool root.")
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prepared_jobs'")
            if table.fetchone():
                registration = _preparation(db, identity)
                if registration:
                    # Keep the original catalog spelling even if cwd resolves a symlink.
                    return (*identity[:-1], registration[0])
    raise ValueError("No DLite preparation recorded for this target. Run DLite prepare-job before submitting.")


def record(row=None):
    path = operations_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(path))) as db, db:
        db.execute(SCHEMA)
        if row is None:
            db.execute(PREPARATION_SCHEMA)
            return
        inserted = db.execute("""INSERT OR IGNORE INTO submissions
            (machine, scheduler, project_uid, target_uid, target_kind, root, job_id,
             submitted_at, dependency, nodes, walltime) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", row)
        if not inserted.rowcount:
            previous = db.execute("""SELECT project_uid, target_uid, target_kind, root
                FROM submissions WHERE machine=? AND scheduler=? AND job_id=?""",
                                  (row[0], row[1], row[6])).fetchone()
            if previous != row[2:6]:
                raise ValueError("job ID already recorded for a different target")


def marker(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"expected a JSON object in {path}")
    return data


def one(name, *values):
    if any(value is not None and (not isinstance(value, str) or not value.strip()) for value in values):
        raise ValueError(f"invalid {name}")
    known = {value for value in values if value}
    if len(known) > 1:
        raise ValueError(f"conflicting {name} values")
    if not known:
        raise ValueError(f"missing {name}")
    return known.pop()


def target(args, root):
    pool = marker(root / "datamak_pool.json")
    packet = marker(root / "datamak_lite.json")
    uid = one("pool or run UID", args.pool_uid, args.run_uid, pool.get("pool_uid"),
              packet.get("root_uid"))
    entity = next((e for e in packet.get("entities", []) if e.get("uid") == uid), {})
    metadata = entity.get("metadata", {})
    is_run = entity.get("type") in ("run", "simulation", "simulation_run")
    kind = one("target type", "pool" if pool or args.pool_uid or entity.get("type") == "pool" else None,
               "simulation" if args.run_uid or is_run else None)
    projects = [rel.get("target_uid") for rel in packet.get("relations", [])
                if rel.get("source_uid") == uid and rel.get("relation_type") == "member_of"
                and (kind == "pool" or rel.get("metadata", {}).get("target_type") == "project")]
    project = one("project UID", args.project_uid, pool.get("project_uid"),
                  metadata.get("project_uid"), *projects)
    sites = (args.machine, _site_marker(pool), _site_marker(metadata))
    machine = one("machine", *(machine_name(site) for site in sites if site is not None))
    scheduler = one("scheduler", args.scheduler, SITES[machine])
    return machine, scheduler, project, uid, kind, pool.get("pool_root") or str(root)


def directives(script, prefix):
    """Read only scheduler directives preceding the first command."""
    try:
        if script.is_file():
            with script.open(encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        break
                    if line.startswith(prefix):
                        yield from shlex.split(line[len(prefix):], comments=True)
    except (OSError, ValueError):
        return  # Let the scheduler diagnose an unreadable or malformed script.


def resources(scheduler, root, flags):
    """Extract only dependency and allocation fields. Command-line values win."""
    dependency = nodes = walltime = None
    pbs = scheduler == "pbs"
    for options in (directives(root / flags[-1], "#PBS" if pbs else "#SBATCH") if flags else (),
                    iter(flags)):
        for flag in options:
            if pbs and flag[:2] in ("-l", "-W"):
                value = flag[2:] or next(options, "")
                for item in value.split(","):
                    key, _, val = item.partition("=")
                    if key == "depend":
                        dependency = val
                    elif key == "walltime":
                        walltime = val
                    elif key in ("select", "nodes"):
                        chunks = [part.split(":", 1)[0] for part in val.split("+")]
                        if all(chunk.isdecimal() for chunk in chunks):
                            nodes = sum(map(int, chunks))
            elif not pbs:
                if flag.startswith("--"):
                    key, _, val = flag.partition("=")
                else:
                    key, val = flag[:2], flag[2:]
                if key in ("-d", "--dependency"):
                    dependency = val or next(options, "")
                elif key in ("-N", "--nodes"):
                    val = val or next(options, "")
                    nodes = int(val) if val.isdecimal() else None
                elif key in ("-t", "--time"):
                    walltime = val or next(options, "")
    return dependency, nodes, walltime


def job_number(scheduler, value):
    if scheduler == "slurm":
        pattern = r"[0-9]+(?:;[A-Za-z0-9_.-]+)?"  # --parsable can append the cluster.
    else:
        pattern = r"[0-9]+(?:\[[0-9]*\])?(?:\.[A-Za-z0-9-]+)*"
    if not re.fullmatch(pattern, value):
        raise ValueError(f"invalid {scheduler} job ID")
    return value.partition(";")[0]


def repair_options(scheduler, details):
    """Recover recorded fields without echoing arbitrary scheduler options."""
    dependency, nodes, walltime = details
    flags = []
    if scheduler == "pbs":
        if dependency:
            flags.extend(["-W", f"depend={dependency}"])
        if nodes:
            flags.extend(["-l", f"select={nodes}"])
        if walltime:
            flags.extend(["-l", f"walltime={walltime}"])
    else:
        flags = [f"--{key}={value}" for key, value in zip(("dependency", "nodes", "time"), details)
                 if value is not None]
    return ["--", *flags] if flags else []


def utc_stamp(value=None, field="--submitted-at"):
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    if value is None:
        return datetime.now(timezone.utc).strftime(fmt)
    # Python 3.6 lacks fromisoformat and strptime cannot parse a colon in %z.
    stamp = re.fullmatch(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?(?:Z|[+-]00:?00)", value)
    if not stamp:
        raise ValueError(f"{field} requires a UTC timestamp")
    return datetime.strptime("{}T{}Z".format(*stamp.groups()), fmt).strftime(fmt)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument("--machine", type=machine_name, choices=tuple(SITES))
    parser.add_argument("--scheduler", choices=("pbs", "slurm"))
    parser.add_argument("--project-uid")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--pool-uid")
    group.add_argument("--run-uid")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="submission directory")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--init", action="store_true", help="create the database without submitting")
    action.add_argument("--record-job", help="record an existing job without submitting")
    parser.add_argument("--submitted-at", help="UTC submission time for --record-job")
    argv = sys.argv[1:] if argv is None else argv
    cut = argv.index("--") if "--" in argv else len(argv)
    args, flags = parser.parse_args(argv[:cut]), argv[cut + 1:]
    if (args.record_job is not None or args.submitted_at is not None) and not (
            args.record_job and args.submitted_at):
        parser.error("--record-job and --submitted-at must be supplied together")
    try:
        if args.init:
            if flags:
                parser.error("--init takes no scheduler arguments")
            record()
            return 0
        if not args.record_job and not flags:
            parser.error("expected -- [scheduler options] script")
        root = args.root.expanduser().absolute()
        identity = target(args, root)
        machine, scheduler, project, uid, kind, _ = identity
        details = resources(scheduler, root, flags)
        if args.record_job:
            job = job_number(scheduler, args.record_job)
            submitted = utc_stamp(args.submitted_at)
        else:
            identity = require_preparation(identity, root)
            command = ["qsub"] if scheduler == "pbs" else ["sbatch", "--parsable"]
            result = subprocess.run(command + flags, cwd=root, stdout=subprocess.PIPE, universal_newlines=True)
            if result.returncode:
                return result.returncode
            try:
                job = job_number(scheduler, result.stdout.strip())
            except ValueError:
                print("Scheduler returned success without a recognizable ID. Check the queue before "
                      f"resubmitting. Scheduler output: {result.stdout.strip()}", file=sys.stderr)
                return 1
            submitted = utc_stamp()
        try:
            record((*identity, job, submitted, *details))
        except (OSError, sqlite3.Error, ValueError) as exc:
            if args.record_job:
                raise
            repair = [sys.executable, str(Path(__file__).absolute()), "--machine", machine,
                      "--project-uid", project, "--pool-uid" if kind == "pool" else "--run-uid",
                      uid, "--root", str(root), "--record-job", job, "--submitted-at", submitted]
            repair.extend(repair_options(scheduler, details))
            repair_command = " ".join(shlex.quote(arg) for arg in repair)
            print(f"WARNING: scheduler accepted {job}, but DLite recording failed ({exc}). "
                  f"Do not resubmit. Record it with\n{repair_command}", file=sys.stderr)
        print(job)
        return 0
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
