"""Account-wide scheduler observations for the Mac dashboard.

This is a view of allocations. No code here writes simulation states or claims.
"""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import sqlite3
from typing import Callable

from .hpc_history import (_IDS, _recorded_roots, _same_account, clean_path, history_store,
                          path_key, target_root)
from .hpc_sites import SITES
from .project_metadata import utc_stamp
from .run_evidence import FOLLOW_UP_AFTER, POOL_TYPES, RUN_TYPES, entity_location


STATUSES = {"Running", "Pending", "Held", "Finishing", "Suspended", "Completed",
            "Failed", "Terminated", "Unknown"}
_TIMES = ("submitted_at", "started_at", "ended_at", "estimated_start")
_STRINGS = ("job_name", "state", "queue", "walltime", "elapsed", "dependency", "reason",
            "project_uid", "target_uid", "target_kind", "sluid")


def _normalize(machine, owner, stamp, raw):
    if (not isinstance(raw, dict) or raw.get("owner", owner) != owner
            or not isinstance(raw.get("job_id"), str)
            or not _IDS[SITES[machine]].fullmatch(raw["job_id"])
            or not isinstance(raw.get("status"), str) or raw["status"] not in STATUSES):
        return None
    job = {k: raw[k] for k in _STRINGS if isinstance(raw.get(k), str)}
    job.update({k: value for k in _TIMES if (value := utc_stamp(raw.get(k)))})
    job.update({k: raw[k] for k in ("nodes", "exit_code") if type(raw.get(k)) is int})
    job.update(machine=machine, owner=owner, job_id=raw["job_id"], status=raw["status"],
               path=clean_path(raw.get("path")), checked_at=stamp)
    job.setdefault("job_name", raw["job_id"])
    job.setdefault("state", "")
    # A reused allocation number and a requeued launch may have distinct start times.
    job["key"] = json.dumps([machine, owner, raw["job_id"], job.get("submitted_at"),
                             job.get("started_at"), job.get("sluid")], separators=(",", ":"))
    return job


def store_inventory(db, inventory):
    """Replace one owner's queue atomically. Partial checks retain missing rows as stale."""
    machine, owner = inventory.get("machine"), inventory.get("owner")
    stamp, rows = utc_stamp(inventory.get("checked_at")), inventory.get("jobs")
    if (not isinstance(machine, str) or machine not in SITES or not isinstance(owner, str)
            or not owner.strip() or not stamp or not isinstance(rows, list)):
        raise ValueError("Missing scheduler account or check time.")
    prior = db.execute("SELECT * FROM scheduler_snapshot WHERE machine=?", (machine,)).fetchone()
    if prior and prior["checked_at"] and prior["checked_at"] > stamp:
        return bool(prior["complete"])
    complete = inventory.get("complete") is True
    current = {}
    for raw in rows:
        job = _normalize(machine, owner, stamp, raw)
        if job is None or job["key"] in current:
            complete = False
            continue
        current[job["key"]] = job
    if not complete and prior and prior["owner"] == owner:
        ids = {job["job_id"] for job in current.values()}
        for old in json.loads(prior["jobs"]):
            if old["job_id"] not in ids:
                current[old["key"]] = dict(old, stale=True)
    message = None if complete else "Incomplete scheduler reply. Unconfirmed jobs may be missing or stale."
    db.execute("INSERT OR REPLACE INTO scheduler_snapshot VALUES(?,?,?,?,?,?)",
               (machine, owner, stamp, int(complete), message, json.dumps(list(current.values()))))
    return complete


def refresh_jobs(config_dir, machines: list[str], discover: Callable[[str], dict]) -> dict:
    """Fetch each selected site once, concurrently. A failed login never clears the last snapshot."""
    if (not isinstance(machines, list) or not machines
            or any(not isinstance(m, str) or m not in SITES for m in machines)):
        raise ValueError("Choose one or more supported job sites.")
    started = utc_stamp(datetime.now(timezone.utc).isoformat())
    errors = []
    with ThreadPoolExecutor(max_workers=len(SITES)) as executor:
        pending = {m: executor.submit(discover, m) for m in dict.fromkeys(machines)}
        for machine, future in pending.items():
            try:
                data = future.result()
                if not isinstance(data, dict) or data.get("machine") != machine:
                    raise ValueError("Unexpected scheduler host.")
                with history_store(config_dir, write=True) as db:
                    complete = store_inventory(db, data)
                if not complete:
                    errors.append(f"{machine.capitalize()} returned partial results.")
            except (OSError, ValueError, sqlite3.Error) as exc:
                message = str(exc) if isinstance(exc, ValueError) else "Scheduler check unavailable."
                errors.append(f"{machine.capitalize()} · {message}")
                with history_store(config_dir, write=True) as db:
                    old = db.execute("SELECT * FROM scheduler_snapshot WHERE machine=?", (machine,)).fetchone()
                    if old and old["checked_at"] and old["checked_at"] > started:
                        continue
                    cached = [dict(j, stale=True) for j in json.loads(old["jobs"])] if old else []
                    db.execute("""INSERT INTO scheduler_snapshot(machine,complete,message,jobs) VALUES(?,0,?,?)
                                  ON CONFLICT(machine) DO UPDATE SET complete=0,message=excluded.message,
                                  jobs=excluded.jobs""", (machine, message, json.dumps(cached)))
    return {"message": " ".join(errors) or None}


def _canonical(machine, path):
    if machine == "aurora" and path and path.startswith("/flare/"):
        return "/lus/flare/projects/" + path[len("/flare/"):]
    return path_key(machine, path)


class JobDashboard:
    """Link verified receipts or unambiguous submission directories within the visible projects."""

    def __init__(self, config_dir, now: datetime):
        self.sources = {m: dict(machine=m, complete=False, stale=True) for m in SITES}
        self.jobs = []
        self.roots = defaultdict(dict)
        self.cutoff = utc_stamp((now - FOLLOW_UP_AFTER).isoformat())
        try:
            with history_store(config_dir) as db:
                if db and db.execute("SELECT 1 FROM sqlite_master WHERE name='scheduler_snapshot'").fetchone():
                    for row in db.execute("SELECT * FROM scheduler_snapshot"):
                        self._read(row)
        except (ValueError, OSError, sqlite3.Error):
            for source in self.sources.values():
                source.update(complete=False, stale=True, message="Could not read the job cache.")
            self.jobs.clear()

    def _read(self, row):
        site = row["machine"]
        if site not in self.sources:
            return
        stamp = row["checked_at"]
        old = not stamp or stamp < self.cutoff
        self.sources[site].update(owner=row["owner"], checked_at=stamp, message=row["message"],
                                  complete=bool(row["complete"]), stale=old or not row["complete"])
        for job in json.loads(row["jobs"]):
            job["stale"] = bool(job.get("stale") or old)
            self.jobs.append(job)

    def index(self, project, rows, metadata):
        if not self.jobs or project.get("is_private"):
            return
        for row in rows:
            if row["type"] not in POOL_TYPES | RUN_TYPES:
                continue
            info = metadata[row["id"]]
            machine, _ = entity_location(row, info, catalog=True)
            owner = self.sources.get(machine, {}).get("owner")
            if not owner or not _same_account(row, info, owner):
                continue
            roots = {target_root(row, info, machine)}
            roots.update(_recorded_roots(info, machine, owner, software=False))
            link = dict(project_uid=project["uid"], target_uid=row["uid"], target_name=row["name"],
                        target_kind="pool" if row["type"] in POOL_TYPES else "simulation")
            for root in roots:
                if normalized := _canonical(machine, clean_path(root)):
                    self.roots[machine, normalized][project["uid"], row["uid"]] = link

    def result(self):
        jobs = []
        for job in self.jobs:
            site = job["machine"]
            matches = self.roots.get((site, _canonical(site, job.get("path"))), {})
            if job.get("target_uid") or job.get("project_uid"):
                match = matches.get((job.get("project_uid"), job.get("target_uid")))
                links = [match] if match and match["target_kind"] == job.get("target_kind") else []
            else:
                links = list(matches.values()) if len(matches) == 1 else []
            # Only the lookup needs the submission path and unverified receipt identifiers.
            jobs.append({**{k: v for k, v in job.items() if k not in
                            {"path", "project_uid", "target_uid", "target_kind"}}, "links": links})
        return {"scheduler_jobs": jobs, "job_sources": list(self.sources.values())}
