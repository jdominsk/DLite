"""Persist and read reconciled observations on a login host (Python 3.9+)."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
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


def _site_preview(db, path, machine, scheduler, project_uid, jobs, rows):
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
            """INSERT INTO main.submissions
               (machine, scheduler, project_uid, target_uid, target_kind, root, job_id, submitted_at)
               SELECT machine, scheduler, project_uid, target_uid, target_kind, root, job_id, submitted_at
               FROM saved.submissions WHERE machine=? AND scheduler=? AND job_id=?""",
            ((machine, scheduler, job_id) for job_id in ids),
        )


def _site_root(machine, root):
    """Compare recorded paths without following links or opening worker directories."""
    if (not isinstance(root, str) or not root.startswith("/") or root.startswith("//")
            or "\0" in root or ".." in root.split("/")):
        return None
    root = os.path.normpath(root)
    if machine == "polaris" and root.startswith("/grand/"):
        root = "/lus/grand/projects/" + root[len("/grand/"):]
    return root if root != "/" else None


def _site_conflict(db, machine, scheduler, project_uid, identity, evidence):
    """A worker can supply a missing job ID, but cannot override a conflicting receipt."""
    job_id = evidence.get("job_id")
    if not job_id:
        return "submission_uid" in evidence
    owner = db.execute(
        """SELECT project_uid, target_kind, target_uid, root, submitted_at FROM submissions
           WHERE machine=? AND scheduler=? AND job_id=?""", (machine, scheduler, job_id),
    ).fetchone()
    if not owner:
        return "submission_uid" in evidence
    kind, uid, root = json.loads(identity)[:3]
    if (owner[:3] != (project_uid, kind, uid) or evidence.get("submission_uid", uid) != uid
            or ("submission_uid" in evidence and not evidence.get("submitted_at"))):
        return True
    if root is not None:
        normalized = _site_root(machine, root)
        if not normalized or _site_root(machine, owner[3]) != normalized:
            return True
    try:
        submitted = _site_timestamp(owner[4])
        # Scheduler submission can precede recording by a short interval.
        if ("submitted_at" in evidence
                and abs((_site_timestamp(evidence["submitted_at"]) - submitted).total_seconds()) > 120):
            return True
    except (AttributeError, TypeError, ValueError):
        return True
    return "observed_at" in evidence and _site_timestamp(evidence["observed_at"]) < submitted


def reconcile_site(machine, project_uid, jobs, rows, *, schema, preview=False, scheduler="pbs"):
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
            _site_preview(db, path, machine, scheduler, project_uid, jobs, rows)
        # Preserve submission times and resources recorded by the submitter.
        discovered = db.executemany(
            """INSERT OR IGNORE INTO submissions
               (machine, scheduler, project_uid, target_uid, target_kind, root, job_id, submitted_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            ((machine, scheduler, project_uid, job["target_uid"], job["target_kind"], job["root"], job["job_id"],
              _site_timestamp(job["submitted_at"]).strftime("%Y-%m-%dT%H:%M:%SZ")) for job in jobs),
        ).rowcount
        # Keep the allocation's own outcome separate from each worker
        # result. A batch script can exit zero after a checkpoint stop.
        conflicting = set()
        for job in jobs:
            owner = json.dumps([job["target_kind"], job["target_uid"], job["root"]])
            if _site_conflict(db, machine, scheduler, project_uid, owner, job):
                conflicting.add(job["job_id"])
                continue
            if not job.get("job_state"):
                continue
            db.execute(
                """INSERT INTO job_observations
                   (machine, scheduler, job_id, job_state, status_at, exit_code, observed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(machine, scheduler, job_id) DO UPDATE SET
                     job_state=excluded.job_state, status_at=excluded.status_at,
                     exit_code=excluded.exit_code, observed_at=excluded.observed_at
                   WHERE excluded.observed_at > job_observations.observed_at""",
                (machine, scheduler, job["job_id"], job["job_state"], job.get("status_at"), job.get("exit_code"),
                 _site_timestamp(job["observed_at"]).isoformat(timespec="microseconds")),
            )
        reconciled = 0
        for uid, (identity, observation) in rows.items():
            key = machine, project_uid, uid, identity
            if (observation is None or observation.get("job_id") in conflicting
                    or _site_conflict(db, machine, scheduler, project_uid, identity, observation)):
                _site_invalidate(db, machine, scheduler, project_uid, uid, identity)
                continue
            observed_at = _site_timestamp(observation["observed_at"]).isoformat(timespec="microseconds")
            # Existing evidence predates Slurm support and is always PBS.
            stored = {k: v for k, v in observation.items() if not k.startswith("_site_")}
            if scheduler != "pbs":
                stored["_site_scheduler"] = scheduler
            reconciled += db.execute(
                """INSERT INTO run_observations
                   (machine, project_uid, run_uid, identity, job_id, status, observed_at, evidence_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(machine, project_uid, run_uid) DO UPDATE SET
                     identity=excluded.identity, job_id=excluded.job_id, status=excluded.status,
                     observed_at=excluded.observed_at, evidence_json=excluded.evidence_json, valid=1
                   WHERE excluded.observed_at > run_observations.observed_at""",
                (*key, observation.get("job_id"), observation["status"], observed_at,
                 json.dumps(stored, separators=(",", ":"), allow_nan=False)),
            ).rowcount
        result = {"reconciled": reconciled, "discovered": discovered}
        if preview:
            result["observations"] = _site_read(db, machine, scheduler, project_uid, {u: r[0] for u, r in rows.items()})
        return result


def _site_promoted_id(identity, expected, uid, scheduler, evidence):
    """A standalone receipt can supply the exact ID selected on the next pull."""
    job = evidence.get("job_id")
    root = evidence.get("run_dir")
    pattern = (r"[1-9][0-9]*(?:_[0-9]+)?" if scheduler == "slurm"
               else r"[0-9]+(?:\[[0-9]+\])?\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*")
    if (not isinstance(job, str) or not re.fullmatch(pattern, job) or not root
            or evidence.get("submission_uid") != uid or not evidence.get("submitted_at")
            or evidence.get("case_id") is not None or evidence.get("pool_path") is not None):
        return False
    base = ["simulation", uid, root, None, None, root, None]
    return identity == json.dumps([*base, None]) and expected == json.dumps([*base, job])


def _site_invalidate(db, machine, scheduler, project_uid, uid, expected):
    """Invalidate the same identities eligible for replay, retaining the timestamp."""
    key = machine, project_uid, uid
    row = db.execute("""SELECT identity, evidence_json FROM run_observations
                        WHERE machine=? AND project_uid=? AND run_uid=? AND valid=1""", key).fetchone()
    if row:
        identity, raw = row
        item = json.loads(raw)
        if item.get("_site_scheduler", "pbs") == scheduler and (
                identity == expected or _site_promoted_id(identity, expected, uid, scheduler, item)):
            db.execute("""UPDATE run_observations SET valid=0
                          WHERE machine=? AND project_uid=? AND run_uid=?""", key)


def _site_evidence(db, machine, scheduler, project_uid, row, known, unchanged, expected=None):
    uid, identity, job_id, status, observed_at, raw = row
    item = json.loads(raw)
    if (not isinstance(item, dict) or item.pop("_site_scheduler", "pbs") != scheduler
            or item.get("job_id") != job_id or item.get("status") != status
            or _site_timestamp(item["observed_at"]) != _site_timestamp(observed_at)):
        return None
    if expected is not None and identity != expected and not _site_promoted_id(identity, expected, uid, scheduler, item):
        return None
    # Receipt conflicts take precedence even when the caller has seen this evidence.
    if _site_conflict(db, machine, scheduler, project_uid, identity, item):
        return None
    if known is not None:
        # Exclude only poll time. Progress, attempt, checkpoint and scheduler
        # timestamps can independently change what the Mac should retain.
        facts = {key: value for key, value in item.items() if key != "observed_at"}
        # Learning the job ID from this very observation does not change the facts.
        root = item.get("run_dir")
        canonical = json.dumps(["simulation", uid, root, None, None, root, None, job_id])
        if not _site_promoted_id(identity, canonical, uid, scheduler, item):
            canonical = identity
        data = json.dumps([machine, scheduler, project_uid, uid, canonical, facts],
                          sort_keys=True, separators=(",", ":"), allow_nan=False)
        token = hashlib.sha256(data.encode("utf-8")).hexdigest()
        if known.get(uid) == token:
            if unchanged is not None:
                unchanged.append(uid)
            return None
        item["_site_token"] = token
    return item


_SITE_SELECT = """SELECT run_uid, identity, job_id, status, observed_at, evidence_json FROM run_observations
                  WHERE machine=? AND project_uid=? AND valid=1"""


def _site_read(db, machine, scheduler, project_uid, keys, known=None, unchanged=None):
    observations = []
    for uid, identity in keys.items():
        row = db.execute(_SITE_SELECT + " AND run_uid=?", (machine, project_uid, uid)).fetchone()
        if row and isinstance(identity, str):
            item = _site_evidence(db, machine, scheduler, project_uid, row, known, unchanged, identity)
            if item is not None:
                observations.append(item)
    return observations


def read_site(machine, project_uid, keys, *, scheduler="pbs", known=None, unchanged=None):
    """Read selected identities. A known token suppresses only an already verified reply."""
    path = _site_path()
    if not keys or not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_observations'").fetchone():
            return []
        return _site_read(db, machine, scheduler, project_uid, keys, known, unchanged)


def project_observations(machine, project_uid, covered=(), *, scheduler="pbs", known=None, unchanged=None):
    """Bulk pull from the site database only. Never visit any worker directories."""
    path = _site_path()
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_observations'").fetchone():
            return {}
        result = {}
        for row in db.execute(_SITE_SELECT, (machine, project_uid)):
            uid, identity = row[:2]
            if uid not in covered:
                item = _site_evidence(db, machine, scheduler, project_uid, row, known, unchanged)
                if item is not None:
                    result[uid] = [identity, item]
        return result


def cached_terminal_jobs(machine, scheduler, job_ids, *, finished_pools=None):
    """Only reuse a standalone finish when its receipt, allocation and run agree."""
    if scheduler != "slurm" or not job_ids:
        return {}
    import pwd
    if __package__:
        from .status_sync_slurm import _slurm_cached as validate, _slurm_terminal_status as terminal_status
    else:
        validate = globals().get("_slurm_cached")  # Supplied by the streamed Slurm reader.
        terminal_status = globals().get("_slurm_terminal_status")
        if validate is None or terminal_status is None:
            return {}
    path = _site_path()
    try:
        if path.stat().st_uid != os.getuid():
            return {}
        owner = pwd.getpwuid(os.getuid()).pw_name
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        result = {}
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("BEGIN")
            for job in set(job_ids):
                if not isinstance(job, str) or not re.fullmatch(r"[1-9][0-9]*(?:_[0-9]+)?", job):
                    continue
                matches = db.execute(
                    """SELECT s.target_uid, s.root, s.submitted_at, j.job_state, j.status_at,
                              j.exit_code, j.observed_at, r.identity, r.status, r.observed_at, r.evidence_json, s.target_kind
                       FROM submissions s
                       JOIN job_observations j USING(machine, scheduler, job_id)
                       LEFT JOIN run_observations r ON r.machine=s.machine AND r.project_uid=s.project_uid
                            AND r.run_uid=s.target_uid AND r.job_id=s.job_id AND r.valid=1
                       WHERE s.machine=? AND s.scheduler=? AND s.job_id=?""",
                    (machine, scheduler, job),
                ).fetchmany(2)
                if len(matches) != 1:
                    continue
                uid, root, submitted, state, ended, code, observed, identity, status, checked, raw, kind = matches[0]
                try:
                    if kind == "pool":
                        # Suppress another accounting lookup, never return this as a worker outcome.
                        if (finished_pools is not None and terminal_status(state, code)
                                and _site_timestamp(submitted) <= _site_timestamp(ended)
                                <= _site_timestamp(observed) <= _site_timestamp(now)):
                            finished_pools.add(job)
                        continue
                    if kind != "simulation" or not raw:
                        continue
                    item = json.loads(raw)
                    run_dir = item.get("run_dir")
                    base = ["simulation", uid, run_dir, None, None, run_dir, None]
                    if (item.get("_site_scheduler") != scheduler or item.get("submission_uid") != uid
                            or json.loads(identity) not in ([*base, None], [*base, job])
                            or not _site_root(machine, root) or _site_root(machine, run_dir) != _site_root(machine, root)
                            or item.get("pool_path") or item.get("case_id") is not None
                            or (item.get("job_state"), item.get("status"), item.get("exit_code")) != (state, status, code)
                            or _site_timestamp(item["submitted_at"]) != _site_timestamp(submitted)
                            or _site_timestamp(item["status_at"]) != _site_timestamp(ended)
                            or not _site_timestamp(item["observed_at"]) == _site_timestamp(observed) == _site_timestamp(checked)):
                        continue
                    cached = validate(job, item, owner, now)
                    if cached:
                        result[job] = cached
                except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                    continue
        return result
    except (OSError, KeyError, sqlite3.Error):
        # A missing, old or unreadable ledger cannot replace an accounting query.
        return {}
