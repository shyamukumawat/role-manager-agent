"""Background worker:  rolemgr-worker

- runs queued jobs (`src.jobs.service.run_next`), sleeping `worker_poll_seconds` when idle
- every `snapshot_interval_minutes`, queues `inventory.discover` for each non-disabled
  connection, unless one is already queued or running for it (discovery then queues the
  per-account snapshots)
- stops gracefully on SIGTERM / SIGINT (the current job finishes first)
"""

import importlib
import logging
import os
import signal
import socket
import threading
import time
import uuid
from types import FrameType

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.config import get_settings
from src.db.registry import import_all_models
from src.db.session import session_scope
from src.jobs.models import Job
from src.jobs.service import enqueue, registered_types, run_next

log = logging.getLogger("rolemgr.worker")

# Modules whose import registers job handlers (@handler).
HANDLER_MODULES = ("src.inventory.jobs", "src.snapshot.jobs")
DISCOVER_JOB = "inventory.discover"


def load_handlers() -> list[str]:
    import_all_models()  # every mapper configured before the first query
    for name in HANDLER_MODULES:
        importlib.import_module(name)
    return registered_types()


def schedule_discoveries(db: Session) -> list[uuid.UUID]:
    """Queue `inventory.discover` for every connection that should be rediscovered and has no
    discovery queued or running. Returns the ids of the connections queued. Does NOT commit."""
    from src.inventory.service import active_discovery_targets

    pending = {
        str((payload or {}).get("connection_id"))
        for payload in db.scalars(
            select(Job.payload).where(Job.type == DISCOVER_JOB,
                                      Job.status.in_(("queued", "running")))
        )
    }
    queued: list[uuid.UUID] = []
    for conn in active_discovery_targets(db):
        if str(conn.id) in pending:
            continue
        enqueue(db, DISCOVER_JOB, {"connection_id": str(conn.id)})
        queued.append(conn.id)
    return queued


class Worker:
    def __init__(self, worker_id: str | None = None) -> None:
        self.worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}"
        self.settings = get_settings()
        self._stop = threading.Event()
        self._next_schedule = 0.0  # monotonic time; 0 = schedule on the first iteration

    def stop(self, signum: int | None = None, _frame: FrameType | None = None) -> None:
        if signum is not None:
            log.info("received %s, shutting down after the current job",
                     signal.Signals(signum).name)
        self._stop.set()

    def maybe_schedule(self, now: float | None = None) -> list[uuid.UUID]:
        now = time.monotonic() if now is None else now
        if now < self._next_schedule:
            return []
        self._next_schedule = now + self.settings.snapshot_interval_minutes * 60
        try:
            with session_scope() as db:
                queued = schedule_discoveries(db)
        except Exception:  # noqa: BLE001 - scheduling must never kill the worker
            log.exception("scheduling discoveries failed")
            return []
        if queued:
            log.info("scheduled discovery for %d connection(s)", len(queued))
        return queued

    def run_once(self) -> bool:
        """One iteration: maybe schedule, then run at most one job. True if a job ran."""
        self.maybe_schedule()
        return run_next(self.worker_id)

    def run(self) -> None:
        log.info("worker %s started; job types: %s", self.worker_id, ", ".join(load_handlers()))
        while not self._stop.is_set():
            try:
                ran = self.run_once()
            except Exception:  # noqa: BLE001 - e.g. the database is briefly unavailable
                log.exception("worker iteration failed")
                ran = False
            if not ran:
                self._stop.wait(self.settings.worker_poll_seconds)
        log.info("worker %s stopped", self.worker_id)


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("ROLEMGR_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    worker = Worker()
    signal.signal(signal.SIGTERM, worker.stop)
    signal.signal(signal.SIGINT, worker.stop)
    worker.run()


if __name__ == "__main__":
    main()
