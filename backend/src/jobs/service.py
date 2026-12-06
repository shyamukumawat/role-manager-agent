"""Postgres-backed job queue (works on SQLite for tests, without row locking).

Producers:
    from src.jobs.service import enqueue
    job = enqueue(db, "snapshot.account", {"account_id": str(acc.id)})
    db.commit()

Consumers register a handler once (at import time of their module):
    from src.jobs.service import handler

    @handler("snapshot.account")
    def run_snapshot(db: Session, payload: dict) -> dict | None:
        ...  # return a small JSON-able result (stored on the job) or None

The worker calls `run_next(worker_id)` in a loop. A handler runs inside its own transaction;
if it raises, the job is retried with exponential backoff until max_attempts, then `failed`.
"""

import logging
import traceback
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from src.common.time import utcnow
from src.db.session import session_scope
from src.jobs.models import Job

log = logging.getLogger(__name__)

Handler = Callable[[Session, dict[str, Any]], dict[str, Any] | None]
_HANDLERS: dict[str, Handler] = {}

STALE_LOCK = timedelta(minutes=15)


def handler(job_type: str) -> Callable[[Handler], Handler]:
    def deco(fn: Handler) -> Handler:
        _HANDLERS[job_type] = fn
        return fn

    return deco


def registered_types() -> list[str]:
    return sorted(_HANDLERS)


def enqueue(
    db: Session,
    job_type: str,
    payload: dict[str, Any] | None = None,
    *,
    priority: int = 0,
    delay: timedelta | None = None,
    max_attempts: int = 3,
) -> Job:
    """Add a job. Does NOT commit."""
    job = Job(
        type=job_type,
        payload=payload or {},
        priority=priority,
        run_after=utcnow() + (delay or timedelta(0)),
        max_attempts=max_attempts,
    )
    db.add(job)
    db.flush()
    return job


def claim(db: Session, worker_id: str, types: list[str] | None = None) -> Job | None:
    """Atomically take the next runnable job (FOR UPDATE SKIP LOCKED on Postgres)."""
    now = utcnow()
    stmt = (
        select(Job)
        .where(
            or_(
                Job.status == "queued",
                (Job.status == "running") & (Job.locked_at < now - STALE_LOCK),  # crashed worker
            ),
            Job.run_after <= now,
        )
        .order_by(Job.priority.desc(), Job.run_after, Job.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if types:
        stmt = stmt.where(Job.type.in_(types))
    job = db.scalars(stmt).first()
    if job is None:
        return None
    job.status = "running"
    job.locked_by = worker_id
    job.locked_at = now
    job.attempts += 1
    db.flush()
    return job


def run_next(worker_id: str, types: list[str] | None = None) -> bool:
    """Claim and run one job. Returns False when the queue had nothing runnable."""
    with session_scope() as db:
        job = claim(db, worker_id, types or registered_types())
        if job is None:
            return False
        job_id, job_type, payload = job.id, job.type, dict(job.payload or {})

    fn = _HANDLERS.get(job_type)
    try:
        if fn is None:
            raise RuntimeError(f"No handler registered for job type '{job_type}'")
        with session_scope() as db:
            result = fn(db, payload)
        with session_scope() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.status, job.result, job.finished_at = "done", result, utcnow()
            job.locked_by = job.locked_at = None
    except Exception as exc:  # noqa: BLE001 - a job must never kill the worker
        log.warning("job %s (%s) failed: %s", job_id, job_type, exc)
        with session_scope() as db:
            job = db.get(Job, job_id)
            assert job is not None
            job.last_error = f"{exc}\n{traceback.format_exc(limit=5)}"[:4000]
            job.locked_by = job.locked_at = None
            if job.attempts >= job.max_attempts:
                job.status, job.finished_at = "failed", utcnow()
            else:
                job.status = "queued"
                job.run_after = utcnow() + timedelta(seconds=10 * 2 ** (job.attempts - 1))
    return True


def run_until_empty(worker_id: str = "inline", max_jobs: int = 100) -> int:
    """Test helper: drain the queue synchronously. Returns jobs processed."""
    count = 0
    while count < max_jobs and run_next(worker_id):
        count += 1
    return count
