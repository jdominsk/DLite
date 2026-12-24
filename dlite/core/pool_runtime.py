"""Reusable SQLite state transitions for allocation-local worker pools."""

from __future__ import annotations

import datetime as _datetime
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Sequence


CLAIMABLE_STATUSES = ("PENDING", "INTERRUPTED")


@dataclass(frozen=True)
class ProcessResult:
    status: str
    message: str


def utc_now() -> str:
    return _datetime.datetime.now(_datetime.timezone.utc).replace(
        microsecond=0
    ).isoformat().replace("+00:00", "Z")


def classify_process_result(
    exit_code: int, *, walltime_stop_requested: bool
) -> ProcessResult:
    """Classify only from the process result and explicit stop protocol.

    Log text is diagnostic evidence, not an exit-status authority. In
    particular, accumulated warnings or tracebacks must never overwrite a
    successful scheduler/application return code.
    """

    if walltime_stop_requested:
        return ProcessResult(
            "INTERRUPTED",
            "Walltime monitor requested a clean stop; restart state retained",
        )
    if int(exit_code) == 0:
        return ProcessResult("SUCCESS", "Application launcher exited successfully")
    return ProcessResult("CRASHED", "Application launcher exited nonzero")


def _claim_job_fields(row: sqlite3.Row) -> dict[str, Optional[str]]:
    """Clear stale IDs on every claim. Never guess between two schedulers."""
    pbs = os.environ.get("PBS_JOBID")
    slurm = os.environ.get("SLURM_JOB_ID")
    if pbs and slurm:
        pbs = slurm = None
    if not pbs or not re.fullmatch(r"[0-9]+(?:\[[0-9]*\])?(?:\.[A-Za-z0-9-]+)*", pbs):
        pbs = None
    if not slurm or not re.fullmatch(r"[0-9]+(?:_[0-9]+)?", slurm):
        slurm = None
    fields = {"pbs_job_id": pbs, "slurm_job_id": slurm, "job_id": pbs or slurm}
    return {name: value for name, value in fields.items() if name in row.keys()}


def controls_available(conn: sqlite3.Connection) -> bool:
    """The worker database is separate from the DLite project catalog."""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_control'"
    ).fetchone() is not None


def initialize_workers(conn: sqlite3.Connection) -> None:
    """Opt in once under the allocation lock, before any worker starts."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM runs WHERE status='RUNNING' LIMIT 1").fetchone():
            raise ValueError("Cannot reset worker controls during an active claim")
        if not any(row[1] == "restart_path" for row in conn.execute("PRAGMA table_info(runs)")):
            conn.execute("ALTER TABLE runs ADD COLUMN restart_path TEXT")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS worker_control (
                run_id INTEGER PRIMARY KEY REFERENCES runs(id),
                worker_id INTEGER NOT NULL,
                job_id TEXT NOT NULL,
                stop_path TEXT,
                deadline REAL NOT NULL,
                next_id INTEGER UNIQUE REFERENCES runs(id)
            )
        """)
        # A NULL stop path holds the case until the next allocation.
        conn.execute("DELETE FROM worker_control")
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS worker_control_active
                        ON worker_control(worker_id) WHERE stop_path IS NOT NULL""")


def _closing(path: Path, deadline: float) -> bool:
    return (time.time() >= deadline or not path.parent.is_dir()
            or (path.parent / "STOP_CLAIMING").exists()
            or (path.parent / "stop-claiming").exists()
            or (path.parent / ".walltime_stop_requested").exists())


def request_handoff(
    conn: sqlite3.Connection, worker_id: int, expected_case: Optional[str] = None,
    *, root: Path, expected_job: Optional[str] = None,
) -> str:
    """Reserve a waiting case. Only the allocation manager signals the solver."""
    conn.row_factory = sqlite3.Row
    if not controls_available(conn):
        raise ValueError("This pool has no per-worker controls. Use a handoff-enabled launcher.")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("""
            SELECT c.*, r.case_id FROM worker_control c JOIN runs r ON r.id=c.run_id
            WHERE c.worker_id=? AND c.stop_path IS NOT NULL
              AND r.worker_id=c.worker_id AND r.status='RUNNING'
        """, (worker_id,)).fetchone()
        if current is None:
            raise ValueError(f"No active claim for worker {worker_id}")
        if expected_job is not None and current["job_id"] != expected_job:
            raise ValueError(f"Worker {worker_id} belongs to job {current['job_id']}")
        if expected_case is not None and current["case_id"] != expected_case:
            raise ValueError(f"Worker {worker_id} is now running {current['case_id']}")
        if current["next_id"] is not None:
            raise ValueError("A handoff is already pending for this worker")
        path = Path(current["stop_path"])
        if _closing(path, current["deadline"]) or path.exists():
            raise ValueError("The worker is stopping or the allocation has closed")
        waiting = conn.execute("""
            SELECT * FROM runs WHERE status IN ('PENDING','INTERRUPTED')
              AND id NOT IN (SELECT run_id FROM worker_control)
              AND id NOT IN (SELECT next_id FROM worker_control WHERE next_id IS NOT NULL)
            ORDER BY status='PENDING' DESC, id LIMIT 1
        """).fetchone()
        if waiting is None:
            raise ValueError("No unreserved case is waiting. The current run will continue.")
        for key in ("input_path", "restart_path"):
            if key in waiting.keys() and waiting[key] and not (root / waiting[key]).exists():
                raise ValueError(f"Missing {key} for {waiting['case_id']}. No stop requested.")
        conn.execute("UPDATE worker_control SET next_id=? WHERE run_id=?",
                     (waiting["id"], current["run_id"]))
        message = (f"Job {current['job_id']} worker {worker_id} "
                   f"{current['case_id']} -> {waiting['case_id']}")
        conn.execute("""INSERT INTO events(run_id,event,status,worker_id,message,created_at)
                        VALUES (?, 'HANDOFF_REQUEST', 'RUNNING', ?, ?, ?)""",
                     (current["run_id"], worker_id, message, utc_now()))
    return message


def dispatch_handoffs(
    conn: sqlite3.Connection, *, job_id: str, active: Mapping[int, Path],
) -> list[int]:
    """Poll committed requests under the manager lock. Signal only live local paths."""
    if conn.in_transaction:
        raise ValueError("Poll handoffs outside a transaction")
    requests = conn.execute("""
        SELECT c.worker_id,c.stop_path,c.deadline FROM worker_control c
        JOIN runs r ON r.id=c.run_id AND r.worker_id=c.worker_id
        WHERE c.job_id=? AND c.stop_path IS NOT NULL AND c.next_id IS NOT NULL
          AND r.status='RUNNING' ORDER BY c.worker_id
    """, (job_id,)).fetchall()
    signalled = []
    errors = []
    for worker, registered, deadline in requests:
        path = active.get(worker)
        if path is None or str(path) != registered or _closing(path, deadline):
            continue
        try:
            path.touch(exist_ok=False)
        except FileExistsError:
            continue
        except OSError as exc:
            errors.append(f"worker {worker}: {exc}")
            continue
        signalled.append(worker)
    if errors:
        raise OSError("Could not request checkpoints for " + ", ".join(errors))
    return signalled


def claim_next_run(
    conn: sqlite3.Connection,
    *,
    worker_id: int,
    claimable_statuses: Sequence[str] = CLAIMABLE_STATUSES,
    timestamp: Optional[str] = None,
    job_id: Optional[str] = None,
    stop_path: Optional[Path] = None,
    deadline: Optional[float] = None,
) -> Optional[sqlite3.Row]:
    """Claim by ID, honoring any reservation for this worker first."""
    if not claimable_statuses:
        raise ValueError("claimable_statuses must not be empty")
    controlled = any(v is not None for v in (job_id, stop_path, deadline))
    if controlled and (not job_id or stop_path is None or deadline is None):
        raise ValueError("Supply job_id, a unique stop_path and the claim deadline together")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        placeholders = ",".join("?" for _ in claimable_statuses)
        if controlled:
            if not controls_available(conn):
                raise ValueError("Initialize per-worker controls before the first claim")
            if not stop_path.is_absolute() or stop_path.exists():
                raise ValueError("Use an unused absolute stop path for each claim")
            if _closing(stop_path, deadline):
                return None
            if conn.execute("SELECT 1 FROM worker_control WHERE job_id<>? OR stop_path=?",
                            (job_id, str(stop_path))).fetchone():
                raise ValueError("Different allocation or duplicate worker stop path")
            row = conn.execute(f"""
                SELECT r.* FROM runs r LEFT JOIN worker_control c ON c.next_id=r.id
                WHERE r.status IN ({placeholders})
                  AND r.id NOT IN (SELECT run_id FROM worker_control)
                  AND (c.worker_id IS NULL OR c.worker_id=?)
                ORDER BY c.next_id IS NULL, r.id LIMIT 1
            """, (*claimable_statuses, worker_id)).fetchone()
        else:
            if controls_available(conn):
                raise ValueError("This allocation uses per-worker stop paths")
            row = conn.execute(f"SELECT * FROM runs WHERE status IN ({placeholders}) "
                               "ORDER BY id LIMIT 1", tuple(claimable_statuses)).fetchone()
        if row is None:
            return None
        if controlled:
            conn.execute("UPDATE worker_control SET next_id=NULL WHERE worker_id=? AND next_id=?",
                         (worker_id, row["id"]))
            conn.execute("""INSERT INTO worker_control(run_id,worker_id,job_id,stop_path,deadline)
                            VALUES (?,?,?,?,?)""", (row["id"], worker_id, job_id, str(stop_path), deadline))
        when = timestamp or utc_now()
        jobs = _claim_job_fields(row)
        job_updates = "".join(f", {column}=?" for column in jobs)
        conn.execute(
            f"""UPDATE runs SET status='RUNNING', worker_id=?, claimed_at=?, started_at=?,
                finished_at=NULL, exit_code=NULL, last_error=NULL{job_updates} WHERE id=?""",
            (worker_id, when, when, *jobs.values(), row["id"]),
        )
        conn.execute("""INSERT INTO events(run_id,event,status,worker_id,message,created_at)
                        VALUES (?, 'CLAIM', 'RUNNING', ?, ?, ?)""",
                     (row["id"], worker_id, "Atomic worker claim", when))
    return row


def finish_run(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    worker_id: int,
    exit_code: int,
    walltime_stop_requested: bool = False,
    stdout_log: Optional[str] = None,
    stderr_log: Optional[str] = None,
    timestamp: Optional[str] = None,
    stopped: bool = False,
    checkpoint: Optional[str] = None,
    stop_path: Optional[Path] = None,
) -> ProcessResult:
    """Save the launcher's verified checkpoint and outcome together with the finish."""
    when = timestamp or utc_now()
    with conn:
        # Existing launchers may have staged a restart_path update in this transaction.
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        control = None
        if controls_available(conn):
            control = conn.execute("""
                SELECT c.next_id,c.stop_path,c.deadline FROM worker_control c
                JOIN runs r ON r.id=c.run_id AND r.worker_id=c.worker_id
                WHERE c.run_id=? AND c.worker_id=? AND c.stop_path IS NOT NULL
                  AND r.status='RUNNING'
            """, (run_id, worker_id)).fetchone()
            if control is None:
                raise ValueError(f"Worker {worker_id} no longer owns run {run_id}")
        if control is None and (stopped or stop_path is not None or checkpoint is not None):
            raise ValueError("No active per-worker control for this finish")
        result = classify_process_result(exit_code, walltime_stop_requested=walltime_stop_requested)
        if control is not None:
            next_id, registered, deadline = control
            path = Path(registered)
            if stop_path is not None and path != stop_path:
                raise ValueError("Stop path belongs to another attempt")
            closing = walltime_stop_requested or _closing(path, deadline)
            # The launcher validates the solver's own stop receipt and checkpoint format.
            # A request or a previous restart alone cannot establish a clean stop.
            if exit_code:
                result = classify_process_result(exit_code, walltime_stop_requested=False)
            elif stopped or walltime_stop_requested:
                if not stopped or not path.is_file() or not checkpoint or not Path(checkpoint).exists():
                    result = ProcessResult("CRASHED", "Missing clean-stop or checkpoint evidence")
                elif closing:
                    result = ProcessResult("INTERRUPTED", f"Allocation stop. Checkpoint {checkpoint}")
                elif next_id is not None:
                    result = ProcessResult("INTERRUPTED", f"Manual handoff to run {next_id}. Checkpoint {checkpoint}")
                else:
                    result = ProcessResult("INTERRUPTED", f"Worker stopped. Checkpoint {checkpoint}")
            if result.status != "CRASHED" and checkpoint:
                conn.execute("UPDATE runs SET restart_path=? WHERE id=?", (str(checkpoint), run_id))
            if not closing and result.status != "CRASHED" and (stopped or next_id is not None):
                conn.execute("UPDATE worker_control SET stop_path=NULL WHERE run_id=?", (run_id,))
            else:
                conn.execute("DELETE FROM worker_control WHERE run_id=?", (run_id,))
        error = None if result.status == "SUCCESS" or (
            control is not None and result.status == "INTERRUPTED"
        ) else result.message
        cursor = conn.execute("""
            UPDATE runs SET status=?, finished_at=?, exit_code=?, stdout_log=?, stderr_log=?,
                last_error=? WHERE id=?
        """, (result.status, when, exit_code, stdout_log, stderr_log, error, run_id))
        if cursor.rowcount != 1:
            raise ValueError(f"Unknown run id {run_id}")
        conn.execute("""INSERT INTO events(run_id,event,status,worker_id,message,created_at)
                        VALUES (?, 'FINISH', ?, ?, ?, ?)""",
                     (run_id, result.status, worker_id, result.message, when))
    return result


def recover_stale_running(
    conn: sqlite3.Connection, *, timestamp: Optional[str] = None
) -> int:
    """Make stale RUNNING rows restart-claimable without touching run files."""

    when = timestamp or utc_now()
    rows = conn.execute("SELECT id FROM runs WHERE status='RUNNING'").fetchall()
    for row in rows:
        run_id = int(row[0])
        conn.execute(
            """
            UPDATE runs
            SET status='INTERRUPTED', worker_id=NULL, claimed_at=NULL,
                started_at=NULL, finished_at=?, exit_code=NULL,
                last_error='Recovered stale RUNNING row; restart files preserved'
            WHERE id=?
            """,
            (when, run_id),
        )
        conn.execute(
            """
            INSERT INTO events(run_id,event,status,message,created_at)
            VALUES (?, 'RECOVER', 'INTERRUPTED', ?, ?)
            """,
            (
                run_id,
                "Recovered stale RUNNING row; restart files preserved",
                when,
            ),
        )
    conn.commit()
    return len(rows)
