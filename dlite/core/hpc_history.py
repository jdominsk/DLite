"""Owner-scoped launch history and folder decisions outside project databases."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import re
import sqlite3

from .hpc_sites import SITES
from .project_metadata import utc_stamp
from .repository import ReadOnlyRepository
from .run_evidence import POOL_TYPES, RUN_TYPES, entity_location, object_json, recorded_job_id, remote_location
from .user_config import list_registered_projects, private_registration, user_index_path


_JOBS = """CREATE TABLE IF NOT EXISTS hpc_jobs (
    id INTEGER PRIMARY KEY, machine TEXT NOT NULL, owner TEXT NOT NULL,
    job_id TEXT NOT NULL, submitted_at TEXT NOT NULL, started_at TEXT NOT NULL,
    job_name TEXT, path TEXT, source TEXT, receipt_uid TEXT, receipt_kind TEXT, project_uid TEXT,
    cluster TEXT NOT NULL DEFAULT '', sluid TEXT NOT NULL DEFAULT '',
    UNIQUE(machine,owner,job_id,submitted_at,started_at,cluster,sluid)
);
"""

_SCHEMA = _JOBS + """
CREATE TABLE IF NOT EXISTS scheduler_snapshot (
    machine TEXT PRIMARY KEY, owner TEXT, checked_at TEXT,
    complete INTEGER NOT NULL, message TEXT, jobs TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS history_source (
    machine TEXT PRIMARY KEY, owner TEXT NOT NULL, checked_at TEXT NOT NULL,
    complete_at TEXT, message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS folder_review (
    id INTEGER PRIMARY KEY, machine TEXT NOT NULL, owner TEXT NOT NULL, path TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'new', token TEXT, preview TEXT,
    UNIQUE(machine,owner,path)
);
CREATE TABLE IF NOT EXISTS account_homes (
    machine TEXT NOT NULL, owner TEXT NOT NULL, path TEXT NOT NULL,
    PRIMARY KEY(machine,owner,path)
);
CREATE TABLE IF NOT EXISTS job_states (
    job INTEGER NOT NULL REFERENCES hpc_jobs(id), checked_at TEXT NOT NULL,
    state TEXT NOT NULL, ended_at TEXT, PRIMARY KEY(job,checked_at)
);
"""


def _migrate_launches(db):
    """Widen the original submission key once. Keep row IDs and all existing state links."""
    if any(c["name"] == "sluid" for c in db.execute("PRAGMA table_info(hpc_jobs)")):
        return
    # SQLite cannot extend an inline UNIQUE constraint with ALTER COLUMN.
    # Copy inside this same transaction so a failed write leaves the old cache intact.
    db.execute(_JOBS.replace("IF NOT EXISTS hpc_jobs", "upgraded_jobs"))
    db.execute("INSERT INTO upgraded_jobs SELECT *, '', '' FROM hpc_jobs")
    db.execute("DROP TABLE hpc_jobs")
    db.execute("ALTER TABLE upgraded_jobs RENAME TO hpc_jobs")


@contextmanager
def history_store(config_dir, *, write=False):
    path = user_index_path(config_dir).parent / "folder_history.sqlite"
    if write:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists():
            path.touch(mode=0o600, exist_ok=True)
    elif not path.exists():
        yield None
        return
    db = sqlite3.connect(path.absolute().as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=3)
    try:
        db.row_factory = sqlite3.Row
        db.create_function("path_key", 2, path_key, deterministic=True)
        with db:
            if write:
                db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
                _migrate_launches(db)
            else:
                db.execute("BEGIN")
            yield db
    finally:
        db.close()


def history_cursor(config_dir, machine):
    """Scope incremental lookups to the owner of the last complete reply."""
    with history_store(config_dir) as db:
        row = db and db.execute("SELECT owner,complete_at FROM history_source WHERE machine=?", (machine,)).fetchone()
    return dict(row) if row and row["complete_at"] else None


def history_due(config_dir, machine="polaris"):
    """Reuse complete checks across projects and briefly throttle partial retries."""
    with history_store(config_dir) as db:
        row = db and db.execute("SELECT checked_at,complete_at FROM history_source WHERE machine=?", (machine,)).fetchone()
    if not row:
        return True
    now = datetime.now(timezone.utc)
    for stamp, cooldown in ((row["complete_at"], 300), (row["checked_at"], 30)):
        if stamp:
            age = now - datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if 0 <= age.total_seconds() < cooldown:
                return False
    return True


def clean_path(value):
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//") or len(value) > 4096:
        return None
    path = PurePosixPath(value)
    if ".." in path.parts or str(path) == "/" or any(ord(ch) < 32 for ch in value):
        return None
    return str(path)


def polaris_key(path):
    """Polaris PBS uses the physical Grand prefix. Keep original paths for display and inspection."""
    if isinstance(path, str) and path.startswith("/grand/"):
        return "/lus/grand/projects/" + path[len("/grand/"):]
    return path


def path_key(machine, path):
    return polaris_key(path) if machine == "polaris" else path


_IDS = {
    "pbs": re.compile(r"[0-9]+(?:\[[0-9]+\])?\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*"),
    "slurm": re.compile(r"[1-9][0-9]*(?:_[0-9]+)?"),
}
SLURM_STARTED_STATES = {
    "RUNNING", "SUSPENDED", "COMPLETING", "STOPPED", "RESIZING", "SPECIAL_EXIT", "BOOT_FAIL",
    "CANCELLED", "COMPLETED", "DEADLINE", "FAILED", "NODE_FAIL", "OUT_OF_MEMORY",
    "PREEMPTED", "REQUEUED", "REVOKED", "TIMEOUT",
}
_STATES = {"pbs": {"R", "S", "U", "E", "F", "X"}, "slurm": SLURM_STARTED_STATES}
_SOURCES = {"pbs": ("pbs_workdir", "pbs_output_paths"), "slurm": ("slurm_workdir",)}


def _save_launch(db, machine, owner, stamp, job):
    """Persist only valid starts and changed evidence. Return False on an unresolved row."""
    if not isinstance(job, dict) or job.get("owner") != owner:
        raise ValueError("Unexpected job owner.")
    scheduler = SITES[machine]
    jid, state = job.get("job_id"), job.get("state")
    submit, start = utc_stamp(job.get("submitted_at")), utc_stamp(job.get("started_at"))
    end = utc_stamp(job.get("ended_at"))
    cluster, sluid = "", ""
    if scheduler == "slurm":
        cluster, sluid = job.get("cluster"), job.get("sluid") or ""
        if cluster != machine or not isinstance(sluid, str):
            return False
    if (not isinstance(jid, str) or not _IDS[scheduler].fullmatch(jid)
            or not isinstance(state, str) or state not in _STATES[scheduler]
            or not submit or not start or not submit <= start <= stamp
            or job.get("ended_at") is not None and (not end or not start <= end <= stamp)):
        return False
    path = clean_path(job.get("path")) if job.get("source") in _SOURCES[scheduler] else None
    root = path_key(machine, path)
    key = (machine, owner, jid, submit, start, cluster)
    # Some Slurm installations omit SLUID. Enrich an earlier unambiguous
    # launch in place. A later partial reply must not combine two requeues.
    matches = db.execute("""SELECT * FROM hpc_jobs
        WHERE machine=? AND owner=? AND job_id=? AND submitted_at=? AND started_at=? AND cluster=?
        AND (sluid=? OR sluid='' OR ?='') LIMIT 2""", (*key, sluid, sluid)).fetchall()
    if len(matches) > 1:
        return False
    prior = matches[0] if matches else None
    receipt = (job.get("target_uid"), job.get("target_kind"), job.get("project_uid"))
    if not path or receipt[1] not in ("pool", "simulation") or not all(isinstance(v, str) and v.strip() for v in receipt):
        receipt = (None, None, None)
    new_receipt = receipt[0] and (not prior or not prior["receipt_uid"])
    new_path = path and (not prior or not prior["path"])
    if prior:
        job_key = prior["id"]
        if prior["path"] and path and path_key(machine, prior["path"]) != root:
            return False
        if (prior["receipt_uid"] and receipt[0]
                and (prior["receipt_uid"], prior["receipt_kind"], prior["project_uid"]) != receipt):
            return False
        if sluid and not prior["sluid"]:
            db.execute("UPDATE hpc_jobs SET sluid=? WHERE id=?", (sluid, job_key))
        if new_path or new_receipt:
            db.execute("""UPDATE hpc_jobs SET path=?,source=?,receipt_uid=?,receipt_kind=?,project_uid=?
                          WHERE id=?""", (path, job.get("source"), *receipt, job_key))
    else:
        name = job.get("job_name")
        job_key = db.execute("""INSERT INTO hpc_jobs
            (machine,owner,job_id,submitted_at,started_at,cluster,sluid,job_name,path,source,receipt_uid,receipt_kind,project_uid)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""", (*key, sluid, name if isinstance(name, str) else None,
                                                  path, job.get("source") if path else None, *receipt)).lastrowid
    if new_path or new_receipt:
        db.execute("INSERT OR IGNORE INTO folder_review(machine,owner,path) VALUES(?,?,?)", (machine, owner, root))
        if new_receipt:
            seen = db.execute("""SELECT 1 FROM hpc_jobs WHERE machine=? AND owner=? AND path_key(machine,path)=?
                                 AND receipt_uid=? AND project_uid=? AND id<>? LIMIT 1""",
                              (machine, owner, root, receipt[0], receipt[2], job_key)).fetchone()
            if not seen:
                db.execute("""UPDATE folder_review SET state='new', preview=NULL, token=NULL
                              WHERE machine=? AND owner=? AND path=?""", (machine, owner, root))
    previous = db.execute("""SELECT state,ended_at,checked_at FROM job_states WHERE job=?
                             ORDER BY checked_at DESC LIMIT 1""", (job_key,)).fetchone()
    if previous:
        if previous["state"] == state and (not end or end == previous["ended_at"]):
            return True
        if previous["checked_at"] >= stamp or (previous["ended_at"] and not end):
            return False
    db.execute("INSERT INTO job_states VALUES(?,?,?,?)", (job_key, stamp, state, end))
    return True


def save_history(config_dir, inventory):
    """Append launches and changed states only. Never delete a job missing from a reply."""
    machine = inventory.get("machine") if isinstance(inventory, dict) else None
    if not isinstance(machine, str) or machine not in SITES:
        raise ValueError("Expected job history from a supported HPC site.")
    owner, stamp = inventory.get("owner"), utc_stamp(inventory.get("checked_at"))
    jobs = inventory.get("jobs")
    if not (isinstance(owner, str) and owner.strip() and stamp and isinstance(jobs, list)):
        raise ValueError("Missing HPC account or timestamp.")
    complete = inventory.get("complete") is True
    with history_store(config_dir, write=True) as db:
        old = db.execute("SELECT * FROM history_source WHERE machine=?", (machine,)).fetchone()
        if old and old["checked_at"] > stamp:
            return
        # The live queue includes jobs without starts. Keep them out of folder recovery.
        allocations = inventory.get("scheduler_jobs")
        if (isinstance(allocations, dict) and allocations.get("machine") == machine
                and allocations.get("owner") == owner and utc_stamp(allocations.get("checked_at"))):
            from .job_dashboard import store_inventory
            store_inventory(db, allocations)
        elif old and old["owner"] != owner:
            db.execute("DELETE FROM scheduler_snapshot WHERE machine=? AND owner<>?", (machine, owner))
        homes = inventory.get("home_paths")
        if isinstance(homes, list):
            db.executemany("INSERT OR IGNORE INTO account_homes VALUES(?,?,?)",
                           ((machine, owner, path_key(machine, path)) for raw in homes if (path := clean_path(raw))))
        for job in jobs:
            if not _save_launch(db, machine, owner, stamp, job):
                complete = False
        last = old["complete_at"] if old and old["owner"] == owner else None
        message = "" if complete else "Job history is incomplete. Earlier launches have been retained."
        if last and (datetime.fromisoformat(stamp[:-1]) - datetime.fromisoformat(last[:-1])).days >= 14:
            message += " More than two weeks between checks. Some launches may be missing."
        db.execute("""INSERT INTO history_source VALUES(?,?,?,?,?)
                      ON CONFLICT(machine) DO UPDATE SET owner=excluded.owner, checked_at=excluded.checked_at,
                      complete_at=excluded.complete_at, message=excluded.message""",
                   (machine, owner, stamp, stamp if complete else last, message.strip()))


def projects(config_dir):
    """Only offer registered, uniquely identified public catalogs to the recovery workflow."""
    entries = list_registered_projects(config_dir)
    counts = Counter(entry.get("uid") for entry in entries)
    for entry in entries:
        uid, database = entry.get("uid"), entry.get("database")
        if not uid or counts[uid] != 1 or not database or private_registration(entry):
            continue
        path = Path(database).expanduser()
        if not path.is_absolute() and entry.get("profile"):
            path = Path(entry["profile"]).expanduser().parent / path
        if path.is_absolute() and path.is_file():
            yield uid, path.resolve()


def target_root(row, info, machine="polaris"):
    site, path = entity_location(row, info, catalog=True)
    if site != machine or not path:
        return None
    suffixes = (".db", ".sqlite", ".sqlite3") if row["type"] in POOL_TYPES else (".in", ".toml")
    return str(PurePosixPath(path).parent) if path.endswith(suffixes) else path


def _same_account(row, info, owner):
    """Honor explicit account qualifiers. A bare site name uses the configured login."""
    if not owner:
        return True
    for field in ("owner", "ssh_user", "remote_user"):
        account = info.get(field)
        if isinstance(account, str) and account and account != owner:
            return False
    for value in (info.get("ssh_host"), info.get("remote_host"), info.get("target_machine"),
                  info.get("machine"), info.get("remote_path") or info.get("remote_root") or row["path"]):
        if isinstance(value, str):
            match = re.match(r"(?:ssh://)?([^/@:]+)@", value)
            if match and match[1] != owner:
                return False
    return True


def _recorded_roots(info, machine, owner, *, software):
    """Site-qualified metadata on older local entries can identify the remote launch root."""
    fields = ("target_run_directory", "target_pool_root")
    if software:
        fields += ("executable", "executable_path", "template", "template_path",
                   "template_dir", "template_root", "source_root", "build_dir")
    for field in fields:
        raw = info.get(field)
        if not isinstance(raw, str) or not raw:
            continue
        account = re.match(r"(?:ssh://)?([^/@:]+)@", raw)
        if account and owner and account[1] != owner:
            continue
        site, path = remote_location(raw, info, catalog=True)
        if site != machine or not clean_path(path):
            continue
        if field in ("executable", "executable_path", "template", "template_path"):
            path = str(PurePosixPath(path).parent)
        yield path_key(machine, path)


def _catalog_indexes(config_dir, owners, roots_only):
    """Read each public catalog once, even for a badge covering several machines."""
    catalogs = {}
    types = RUN_TYPES | POOL_TYPES | {"job"}
    indexes = {machine: (catalogs, defaultdict(set), set(), defaultdict(dict)) for machine in owners}
    for project_uid, path in projects(config_dir):
        try:
            with ReadOnlyRepository(path) as repo:
                project = repo.get_entity(project_uid)
                if (project["type"] != repo.project_entity_type
                        or object_json(project["metadata_json"]).get("visibility") == "private"):
                    continue
                rows = repo.list_entities(project_uid=project_uid)
                catalogs[project_uid] = {"name": project["name"], "database": str(path)}
                members = {}
                for row in rows:
                    if row["type"] not in types:
                        continue
                    info = object_json(row["metadata_json"])
                    machine = entity_location(row, info, catalog=True)[0]
                    if machine not in owners or not _same_account(row, info, owners[machine]):
                        if not roots_only:
                            # Never propose an insertion over an existing UID from another site or account.
                            for _, _, _, by_uid in indexes.values():
                                by_uid[row["uid"]][(project_uid, None)] = (row["type"], None, None)
                        continue
                    _, roots, known, by_uid = indexes[machine]
                    root = path_key(machine, target_root(row, info, machine))
                    if row["type"] != "job":
                        if root:
                            roots[root].add(project_uid)
                        # Software roots only suppress ambiguous alerts. They never prove a project identity.
                        software = roots_only and SITES[machine] == "slurm"
                        for target in _recorded_roots(info, machine, owners[machine], software=software):
                            roots[target].add(project_uid)
                    if jid := recorded_job_id(info, row["status"]):
                        known.add((jid, root))
                    if not roots_only:
                        by_uid[row["uid"]][(project_uid, root)] = (row["type"], info.get("case_id"), info.get("pool_uid"))
                        members[row["id"]] = (machine, root)
                if roots_only:
                    continue
                for eid, kind, raw in repo.conn.execute(
                        """SELECT entity_id,event_type,metadata_json FROM event
                           WHERE event_type IN ('remote_attempt','hpc_job_link')"""):
                    machine, root = members.get(eid, (None, None))
                    if not machine:
                        continue
                    event = object_json(raw)
                    jid = event.get("job_id")
                    if (isinstance(jid, str) and jid and event.get("machine", machine) == machine
                            and (not owners[machine] or event.get("owner", owners[machine]) == owners[machine])):
                        location = root if kind == "hpc_job_link" and root else clean_path(event.get("submission_path"))
                        indexes[machine][2].add((jid, path_key(machine, location)))
        except (OSError, ValueError, LookupError, sqlite3.Error):
            continue
    return catalogs, indexes


def catalog_index(config_dir, *, machine="polaris", roots_only=False, owner=None):
    return _catalog_indexes(config_dir, {machine: owner}, roots_only)[1][machine]


def history_rows(db):
    """Only the current authenticated account on each machine is visible."""
    return [dict(row) for row in db.execute("""
        SELECT j.*, s.state, s.ended_at, f.id AS folder_id, f.state AS review
        FROM hpc_jobs j JOIN history_source h USING(machine,owner)
        JOIN job_states s ON s.job=j.id AND s.checked_at=(
            SELECT max(checked_at) FROM job_states WHERE job=j.id)
        LEFT JOIN folder_review f ON f.machine=j.machine AND f.owner=j.owner AND f.path=path_key(j.machine,j.path)
        ORDER BY j.started_at DESC,j.job_id,j.id""")]


def list_folders(config_dir):
    """Show all launches, suggesting only plausible unregistered simulation locations."""
    result = {"machines": list(SITES), "sources": [], "folders": [], "projects": [], "jobs": []}
    with history_store(config_dir) as db:
        if not db:
            return result
        sources = [dict(row) for row in db.execute("SELECT * FROM history_source ORDER BY machine")
                   if row["machine"] in SITES]
        if not sources:
            return result
        rows = history_rows(db)
        homes = set()
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_homes'").fetchone():
            homes = set(map(tuple, db.execute("SELECT machine,owner,path FROM account_homes")))
    result["sources"] = sources
    if len(sources) == 1:
        result.update({k: sources[0][k] for k in ("checked_at", "complete_at", "message")})
    owners = {s["machine"]: s["owner"] for s in sources}
    catalogs, indexes = _catalog_indexes(config_dir, owners, roots_only=True)
    result["projects"] = [{"uid": uid, "name": item["name"]} for uid, item in catalogs.items()]
    counts = {m: Counter(jid for jid, path in index[2] if path) for m, index in indexes.items()}
    groups, candidates = {}, set()
    for row in rows:
        machine, path = row["machine"], row["path"]
        if machine not in indexes:
            continue
        result["jobs"].append(dict(id=str(row["id"]), **{k: row[k] for k in (
            "machine", "job_id", "job_name", "owner", "started_at", "ended_at", "state", "path")}))
        root = path_key(machine, path)
        if (not path or not row["folder_id"] or row["review"] in ("ignored", "recovered")
                or root in indexes[machine][1] or (machine, row["owner"], root) in homes):
            continue
        key = str(row["folder_id"])
        folder = groups.setdefault(key, {
            "id": key, "machine": machine, "owner": row["owner"], "path": path,
            "source": row["source"], "state": row["review"], "job_ids": [],
            "last_seen_at": row["started_at"]})
        if path == root and folder["path"] != root:
            folder.update(path=path, source=row["source"])
        folder["job_ids"].append(row["job_id"])
        folder["first_seen_at"] = row["started_at"]
        # An interactive allocation or a job shared across cases can have
        # a working directory unrelated to the simulations run inside it.
        if (row["receipt_uid"] or SITES[machine] != "slurm"
                or ((row["job_name"] or "").casefold() != "interactive" and counts[machine][row["job_id"]] < 2)):
            candidates.add(key)
    result["folders"] = [f for key, f in groups.items() if key in candidates]
    return result


def selected_folders(config_dir, ids):
    if (not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids)
            or len(ids) != len(set(ids))):
        raise ValueError("Select distinct folders for review.")
    available = {f["id"]: f for f in list_folders(config_dir)["folders"]}
    if not set(ids) <= available.keys():
        raise ValueError("The folder list changed. Reload it before continuing.")
    return [available[i] for i in ids]


def review_folders(config_dir, ids, decision):
    if decision not in ("ignore", "later", "seen"):
        raise ValueError("Unknown folder decision.")
    selected = selected_folders(config_dir, ids)
    with history_store(config_dir, write=True) as db:
        for folder in selected:
            if decision == "seen" and folder["state"] != "new":
                continue
            updated = db.execute("""UPDATE folder_review SET state=?, token=NULL, preview=NULL
                          WHERE id=? AND machine=? AND owner=? AND state=?
                          AND owner=(SELECT owner FROM history_source WHERE machine=folder_review.machine)""",
                       ("ignored" if decision == "ignore" else decision, folder["id"], folder["machine"],
                        folder["owner"], folder["state"]))
            if not updated.rowcount:
                raise ValueError("The folder list changed. Reload it before continuing.")
    return list_folders(config_dir)
