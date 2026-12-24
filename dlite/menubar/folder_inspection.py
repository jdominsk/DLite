"""Inspect one explicitly selected submission directory on a login host (Python 3.9+)."""

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import stat

if __package__:
    from dlite.core.hpc_sites import HOSTS as _INSPECTION_HOSTS, SITES


_POOL_TYPES = {"pool", "simulation_pool"}
_RUN_TYPES = {"simulation", "run", "simulation_segment"}
_CASE_LIMIT = 512


def _file(path, limit):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise ValueError(f"{path.name} is not a regular file within the inspection limit.")
    return True


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field in folder metadata.")
    return result


def _document(path):
    limit = 1024 * 1024
    if not _file(path, limit):
        return {}
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"{path.name} exceeds the inspection limit.")
    data = json.loads(raw, object_pairs_hook=_unique_fields)
    if not isinstance(data, dict) or not data:
        raise ValueError(f"Invalid {path.name}.")
    return data


def _workers(path):
    """Read identity columns from one known table, without creating SQLite journals."""
    fields = ("case_id", "uid", "run_uid", "simulation_uid", "machine", "target_machine", "pool_uid", "project_uid",
              "run_dir", "case_dir", "target_run_directory", "input_path", "job_id", "slurm_job_id", "pbs_job_id",
              "scheduler_job_id", "code")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('runs','cases')").fetchall()
        if len(tables) != 1:
            raise ValueError("No unique worker table in pool.db.")
        table = tables[0][0]
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if table == "cases":
            fields += ("out_dir",)
        if "case_id" not in columns:
            raise ValueError("pool.db has no case identity.")
        selected = [field for field in fields if field in columns]
        rows = db.execute(f"SELECT {', '.join(selected)} FROM {table} LIMIT ?", (_CASE_LIMIT + 1,))
        return [dict(zip(selected, row)) for row in rows]


def _one(label, values):
    found = None
    for value in values:
        if value is None or value == "":
            continue
        if label in ("case_id", "job_id") and type(value) is int:
            value = str(value)
        if (not isinstance(value, str) or not value.strip() or len(value) > 4096
                or any(ord(c) < 32 for c in value) or (found and value != found)):
            raise ValueError(f"Invalid or conflicting {label} in the selected folder.")
        found = value
    return found


def _values(sources, *keys):
    return (item[key] for item in sources for key in keys if item.get(key) is not None)


def _field(sources, *keys):
    return _one(keys[0], _values(sources, *keys))


def _path(root, value, machine="polaris"):
    if not isinstance(value, str) or not value or "\0" in value or ":" in value:
        raise ValueError("Invalid declared path.")
    # The Grand alias is specific to Polaris. Resolve it lexically only.
    if machine == "polaris" and str(root).startswith("/lus/grand/projects/") and value.startswith("/grand/"):
        value = "/lus/grand/projects/" + value[len("/grand/"):]
    elif machine == "polaris" and str(root).startswith("/grand/") and value.startswith("/lus/grand/projects/"):
        value = "/grand/" + value[len("/lus/grand/projects/"):]
    path = root / value
    if ".." in path.parts or not path.is_relative_to(root):
        raise ValueError("A declared path is outside the selected folder.")
    return str(path)


def _packet_entities(packet):
    entities = {}
    for item in packet.get("entities", []):
        uid = _field([item], "uid")
        if not uid or uid in entities:
            raise ValueError("Missing or repeated packet UID.")
        entities[uid] = item
    return entities


def _check_site(sources, machine, scheduler):
    sites = {name: name for name in _INSPECTION_HOSTS}
    sites.update({host: name for name, host in _INSPECTION_HOSTS.items()})
    accepted = {"pbs", "openpbs", "pbspro"} if scheduler == "pbs" else {"slurm"}
    other_id = "slurm_job_id" if scheduler == "pbs" else "pbs_job_id"
    for item in sources:
        # A physics device may appear alongside an explicit target machine.
        target = item.get("target_machine")
        for value in _values([item], "target_machine", "machine"):
            if not value:
                continue
            host = value.rsplit("@", 1)[-1].lower().rstrip(".")
            if target and value != target and host not in sites:
                continue
            if sites.get(host, host) != machine:
                raise ValueError("Metadata identifies another machine.")
        specified = item.get("scheduler")
        if isinstance(specified, dict):
            specified = specified.get("type")
        if item.get(other_id) or (specified and specified.lower() not in accepted):
            raise ValueError("Metadata identifies another scheduler.")


def _target(root, machine, scheduler, sources, pool_uid, case_id=None):
    pool = pool_uid and case_id is None
    uid = _field(sources, "uid", "pool_uid") if pool else _field(sources, "uid", "run_uid", "simulation_uid")
    if not uid and pool_uid and case_id:
        uid = f"{pool_uid}__{case_id}"
    if not uid:
        raise ValueError("Missing target UID.")
    if _field(sources, "pool_uid", "parent_pool_uid") not in (None, pool_uid):
        raise ValueError("Metadata identifies another pool.")
    directories, inputs = [], []
    for value in _values(sources, "path", "remote_path", "run_dir", "case_dir", "out_dir", "target_run_directory"):
        path = _path(root, value, machine)
        if pool and path == str(root / "pool.db"):
            path = str(root)
        if not pool and path.endswith((".in", ".toml")):
            inputs.append(path)
        else:
            directories.append(path)
    if not pool:
        inputs.extend(_path(root, value, machine) for value in _values(sources, "input_path"))
    deck = _one("input_path", inputs)
    if deck:
        directories.append(str(Path(deck).parent))
    if pool:
        directories.extend(_path(root, value, machine)
                           for value in _values(sources, "pool_root", "run_root", "remote_root", "target_pool_root"))
    directory = _one("directory", directories)
    if not directory or (not case_id and directory != str(root)):
        raise ValueError("Missing or mismatched target directory.")
    result = {"uid": uid, "kind": "pool" if pool else "simulation", "path": directory,
              "name": _field(sources[:1], "name") or case_id or uid}
    if case_id:
        result.update(case_id=case_id, pool_uid=pool_uid)
    elif not pool and (explicit_id := _field(sources, "case_id")):
        result["case_id"] = explicit_id
    if deck:
        result["input_path"] = str(Path(deck).relative_to(root))
    if code := _field(sources, "code"):
        result["code"] = code
    job = _field(sources, "job_id", "pbs_job_id", "slurm_job_id", "scheduler_job_id")
    if job:
        pattern = (r"[1-9][0-9]*(?:_[0-9]+)?" if scheduler == "slurm"
                   else r"[0-9]+(?:\[[0-9]+\])?\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*")
        if not re.fullmatch(pattern, job):
            raise ValueError("Incomplete or invalid scheduler job ID.")
        result["job_id"] = job
    return result


def _inspect(root, machine, scheduler):
    packet = _document(root / "datamak_lite.json")
    marker = _document(root / "datamak_pool.json")
    manifest = _document(root / "pool_manifest.json")
    db = root / "pool.db"
    has_db = _file(db, 64 * 1024 * 1024)
    entities = _packet_entities(packet)
    entity = entities.get(packet.get("root_uid"), {})
    if packet and entity.get("type") not in _POOL_TYPES | _RUN_TYPES:
        raise ValueError("Packet has no unique pool or simulation root.")
    sources = [entity, entity.get("metadata", {}), marker, manifest, packet]
    _check_site(sources, machine, scheduler)
    workers = _workers(db) if has_db else []
    pool_uid = _field(sources + workers, "pool_uid")
    if entity.get("type") in _POOL_TYPES:
        pool_uid = _one("pool_uid", [pool_uid, entity["uid"]])
    elif entity and (pool_uid or manifest or marker or has_db):
        raise ValueError("Conflicting pool and standalone simulation metadata.")
    if not pool_uid and not entity:
        raise ValueError("No pool or simulation UID in the selected folder.")
    if pool_uid and has_db:
        sources.append({"pool_uid": pool_uid, "pool_root": str(root)})
    parent = _target(root, machine, scheduler, sources, pool_uid)
    targets = [parent]
    projects = list(_values(sources, "project_uid", "campaign_uid"))
    cases = {}
    if pool_uid:
        declarations = list(_values(sources, "pool_db", "pool_database"))
        declarations.extend(item.get("path") for item in packet.get("artifacts", [])
                            if item.get("entity_uid") == pool_uid
                            and item.get("kind") in ("pool_db", "pool_database", "sqlite_pool_db"))
        if any(_path(root, value, machine) != str(db) for value in declarations):
            raise ValueError("The declared database differs from pool.db.")
        if has_db:
            parent["pool_db"] = str(db)
        elif declarations:
            raise ValueError("The declared pool.db is missing.")
        packet_cases = [e for e in entities.values() if e.get("type") in _RUN_TYPES]
        for group in (packet_cases, manifest.get("cases", []), workers):
            seen = set()
            for case in group:
                parts = [case, case.get("metadata", {})]
                case_id = _field(parts, "case_id")
                if not case_id or case_id in seen:
                    raise ValueError("Missing or repeated case_id.")
                seen.add(case_id)
                cases.setdefault(case_id, []).extend(parts)
                if len(cases) > _CASE_LIMIT:
                    raise ValueError("Too many cases for a bounded folder inspection.")
        for case_id, parts in sorted(cases.items()):
            projects.extend(_values(parts, "project_uid", "campaign_uid"))
            _check_site(parts, machine, scheduler)
            targets.append(_target(root, machine, scheduler, parts, pool_uid, case_id))

    uids = {target["uid"] for target in targets}
    if len(uids) != len(targets) or len({target["path"] for target in targets}) != len(targets):
        raise ValueError("Repeated target UID or directory.")
    for link in packet.get("relations", []):
        if link.get("source_uid") not in uids or link.get("relation_type") != "member_of":
            continue
        uid = link.get("target_uid")
        kind = entities.get(uid, {}).get("type") or link.get("metadata", {}).get("target_type")
        if kind in ("project", "campaign"):
            projects.append(uid)
        elif kind in _POOL_TYPES and uid != pool_uid:
            raise ValueError("Conflicting pool membership.")
    project = _one("project_uid", projects)
    if project in uids:
        raise ValueError("Project and target UIDs overlap.")
    return {"project_uid": project, "targets": targets, "issues": []}


def inspect_folder(root: str, machine: str, scheduler=None):
    """Return review candidates only. Never scan for files, follow links or infer state."""
    try:
        if __package__:
            scheduler = scheduler or SITES.get(machine)
            if scheduler != SITES.get(machine):
                raise ValueError("Scheduler does not match the selected site.")
        if scheduler not in ("pbs", "slurm"):
            raise ValueError("Unsupported scheduler for folder inspection.")
        path = Path(root)
        if (not path.is_absolute() or path.anchor != "/" or path == Path("/") or ".." in path.parts or not machine
                or any(p.is_symlink() for p in (*reversed(path.parents), path)) or not path.is_dir()):
            raise ValueError("Select an accessible absolute directory without symbolic links.")
        return _inspect(path, machine, scheduler)
    except (OSError, sqlite3.Error, ValueError) as error:
        issue = str(error)
    except (TypeError, KeyError, AttributeError, RecursionError):
        issue = "Malformed folder metadata."
    return {"project_uid": None, "targets": [], "issues": [issue]}
