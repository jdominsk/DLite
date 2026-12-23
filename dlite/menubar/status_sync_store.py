"""Persist and read reconciled observations on a login host (Python 3.9+)."""

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3


_SITE_OBSERVATIONS = """CREATE TABLE IF NOT EXISTS run_observations (
    machine TEXT NOT NULL, project_uid TEXT NOT NULL, run_uid TEXT NOT NULL,
    identity TEXT NOT NULL, job_id TEXT, status TEXT NOT NULL, observed_at TEXT NOT NULL,
    evidence_json TEXT NOT NULL, valid INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(machine, project_uid, run_uid)
)"""

_JOB_OBSERVATIONS = """CREATE TABLE IF NOT EXISTS job_observations (
    machine TEXT NOT NULL, scheduler TEXT NOT NULL, job_id TEXT NOT NULL,
    job_state TEXT NOT NULL, status_at TEXT, exit_code INTEGER, observed_at TEXT NOT NULL,
    PRIMARY KEY(machine, scheduler, job_id)
)"""


def _site_path():
    return (Path(os.environ.get("DLITE_HOME") or "~/.dlite").expanduser() / "operations.sqlite").absolute()


def _site_timestamp(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Expected a timestamp with a time zone.")
    return stamp.astimezone(timezone.utc)


def _site_preview(db, path, machine, project_uid, jobs, rows):
    """Copy only the relevant records into the preview's in-memory tables."""
    db.execute("ATTACH DATABASE ? AS saved", (path.as_uri() + "?mode=ro",))
    tables = {row[0] for row in db.execute("SELECT name FROM saved.sqlite_master WHERE type='table'")}
    if "run_observations" in tables:
        db.executemany(
            """INSERT INTO main.run_observations
               SELECT machine, project_uid, run_uid, identity, job_id, status, observed_at, evidence_json, valid
               FROM saved.run_observations WHERE machine=? AND project_uid=? AND run_uid=?""",
            ((machine, project_uid, uid) for uid in rows),
        )
    if "submissions" in tables:
        ids = {job["job_id"] for job in jobs}
        ids.update(item["job_id"] for _, item in rows.values() if item and item.get("job_id"))
        ids.update(row[0] for row in db.execute("SELECT job_id FROM main.run_observations WHERE job_id IS NOT NULL"))
        db.executemany(
            """INSERT INTO main.submissions (machine, scheduler, project_uid, target_uid, target_kind, root, job_id)
               SELECT machine, scheduler, project_uid, target_uid, target_kind, root, job_id
               FROM saved.submissions WHERE machine=? AND scheduler='pbs' AND job_id=?""",
            ((machine, job_id) for job_id in ids),
        )


def _site_conflict(db, machine, project_uid, identity, job_id):
    """A worker can supply a missing job ID, but cannot override a conflicting receipt."""
    if not job_id:
        return False
    owner = db.execute(
        """SELECT project_uid, target_kind, target_uid, root FROM submissions
           WHERE machine=? AND scheduler='pbs' AND job_id=?""", (machine, job_id),
    ).fetchone()
    if not owner:
        return False
    kind, uid, root = json.loads(identity)[:3]
    if owner[:3] != (project_uid, kind, uid):
        return True
    if not root or owner[3] == root:
        return False
    return not owner[3] or os.path.realpath(owner[3]) != os.path.realpath(root)


def reconcile_site(machine, project_uid, jobs, rows, *, schema, preview=False):
    """Commit verified receipts and the latest evidence together, before any Mac import."""
    path = _site_path()
    if not preview:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(":memory:" if preview else str(path), uri=True, timeout=2)) as db, db:
        db.execute("BEGIN" if preview else "BEGIN IMMEDIATE")
        db.execute(schema)
        db.execute(_SITE_OBSERVATIONS)
        db.execute(_JOB_OBSERVATIONS)
        if preview and path.is_file():
            _site_preview(db, path, machine, project_uid, jobs, rows)
        # Preserve submission times and resources recorded by the submitter.
        discovered = db.executemany(
            """INSERT OR IGNORE INTO submissions
               (machine, scheduler, project_uid, target_uid, target_kind, root, job_id, submitted_at)
               VALUES (?, 'pbs', ?, ?, ?, ?, ?, ?)""",
            ((machine, project_uid, job["target_uid"], job["target_kind"], job["root"], job["job_id"],
              _site_timestamp(job["submitted_at"]).strftime("%Y-%m-%dT%H:%M:%SZ")) for job in jobs),
        ).rowcount
        # Keep the PBS allocation's own outcome separate from each worker
        # result. A batch script can exit zero after a checkpoint stop.
        for job in jobs:
            if not job.get("job_state"):
                continue
            owner = json.dumps([job["target_kind"], job["target_uid"], job["root"]])
            if _site_conflict(db, machine, project_uid, owner, job["job_id"]):
                continue
            db.execute(
                """INSERT INTO job_observations
                   (machine, scheduler, job_id, job_state, status_at, exit_code, observed_at)
                   VALUES (?, 'pbs', ?, ?, ?, ?, ?)
                   ON CONFLICT(machine, scheduler, job_id) DO UPDATE SET
                     job_state=excluded.job_state, status_at=excluded.status_at,
                     exit_code=excluded.exit_code, observed_at=excluded.observed_at
                   WHERE excluded.observed_at > job_observations.observed_at""",
                (machine, job["job_id"], job["job_state"], job.get("status_at"), job.get("exit_code"),
                 _site_timestamp(job["observed_at"]).isoformat(timespec="microseconds")),
            )
        reconciled = 0
        for uid, (identity, observation) in rows.items():
            key = machine, project_uid, uid, identity
            if observation is None or _site_conflict(db, machine, project_uid, identity, observation.get("job_id")):
                # Retain the timestamp so a delayed older check cannot revive this row.
                db.execute("""UPDATE run_observations SET valid=0
                              WHERE machine=? AND project_uid=? AND run_uid=? AND identity=?""", key)
                continue
            observed_at = _site_timestamp(observation["observed_at"]).isoformat(timespec="microseconds")
            reconciled += db.execute(
                """INSERT INTO run_observations
                   (machine, project_uid, run_uid, identity, job_id, status, observed_at, evidence_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(machine, project_uid, run_uid) DO UPDATE SET
                     identity=excluded.identity, job_id=excluded.job_id, status=excluded.status,
                     observed_at=excluded.observed_at, evidence_json=excluded.evidence_json, valid=1
                   WHERE excluded.observed_at > run_observations.observed_at""",
                (*key, observation.get("job_id"), observation["status"], observed_at,
                 json.dumps(observation, separators=(",", ":"), allow_nan=False)),
            ).rowcount
        result = {"reconciled": reconciled, "discovered": discovered}
        if preview:
            result["observations"] = _site_read(db, machine, project_uid, {u: r[0] for u, r in rows.items()})
        return result


def _site_read(db, machine, project_uid, keys):
    observations = []
    for uid, identity in keys.items():
        row = db.execute(
            """SELECT job_id, evidence_json FROM run_observations
               WHERE machine=? AND project_uid=? AND run_uid=? AND identity=? AND valid=1""",
            (machine, project_uid, uid, identity),
        ).fetchone()
        # A receipt may have arrived between reconciliation and a later import.
        if row and not _site_conflict(db, machine, project_uid, identity, row[0]):
            observations.append(json.loads(row[1]))
    return observations


def read_site(machine, project_uid, keys):
    """Read one snapshot, limited to the selected runs and their exact source identities."""
    path = _site_path()
    if not keys or not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_observations'").fetchone():
            return []
        return _site_read(db, machine, project_uid, keys)


def project_observations(machine, project_uid, covered=()):
    """Bulk pull from the site database only. Never visit any worker directories."""
    path = _site_path()
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_observations'").fetchone():
            return {}
        rows = db.execute(
            """SELECT run_uid, identity, job_id, evidence_json FROM run_observations
               WHERE machine=? AND project_uid=? AND valid=1""", (machine, project_uid))
        return {uid: [identity, json.loads(data)] for uid, identity, job, data in rows
                if uid not in covered and not _site_conflict(db, machine, project_uid, identity, job)}
