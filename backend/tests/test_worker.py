"""Worker: handler registration, discovery scheduling, the run loop and shutdown."""

import signal

from sqlalchemy import select

from src import worker as worker_mod
from src.common.ids import uuid7
from src.connections.models import Connection
from src.jobs import service as jobs
from src.jobs.models import Job


def _conn(db, name: str, status: str = "active") -> Connection:
    conn = Connection(id=uuid7(), name=name, type="aws_org", auth_method="access_key",
                      management_account_id="123456789012", status=status)
    db.add(conn)
    db.commit()
    return conn


def _discover_jobs(db) -> list[Job]:
    db.expire_all()
    return list(db.scalars(select(Job).where(Job.type == "inventory.discover")))


def test_load_handlers_registers_job_types():
    types = worker_mod.load_handlers()
    assert {"inventory.discover", "snapshot.account"} <= set(types)


def test_schedule_skips_disabled_and_already_queued(db):
    active = _conn(db, "a")
    errored = _conn(db, "b", status="error")
    _conn(db, "c", status="disabled")

    queued = worker_mod.schedule_discoveries(db)
    db.commit()
    assert set(queued) == {active.id, errored.id}
    assert {j.payload["connection_id"] for j in _discover_jobs(db)} == {
        str(active.id), str(errored.id)}

    # Nothing new while those are still queued...
    assert worker_mod.schedule_discoveries(db) == []
    # ...or running.
    for job in _discover_jobs(db):
        job.status = "running"
    db.commit()
    assert worker_mod.schedule_discoveries(db) == []

    # Once finished, the next interval queues them again.
    for job in _discover_jobs(db):
        job.status = "done"
    db.commit()
    assert set(worker_mod.schedule_discoveries(db)) == {active.id, errored.id}


def test_maybe_schedule_respects_interval(db, monkeypatch):
    _conn(db, "a")
    w = worker_mod.Worker("test-worker")
    w.settings = w.settings.model_copy(update={"snapshot_interval_minutes": 30})
    assert len(w.maybe_schedule(now=1000.0)) == 1        # first iteration schedules
    for job in _discover_jobs(db):
        job.status = "done"
    db.commit()
    assert w.maybe_schedule(now=1000.0 + 29 * 60) == []   # not due yet
    assert len(w.maybe_schedule(now=1000.0 + 30 * 60)) == 1  # due again


def test_maybe_schedule_survives_errors(monkeypatch):
    def boom(_db):
        raise RuntimeError("db down")

    monkeypatch.setattr(worker_mod, "schedule_discoveries", boom)
    assert worker_mod.Worker("w").maybe_schedule(now=0.0) == []


def test_run_loop_processes_jobs_and_stops(db, monkeypatch):
    calls: list[int] = []

    @jobs.handler("test.worker_echo")
    def _echo(_db, payload):
        calls.append(payload["n"])
        return {"n": payload["n"]}

    for n in range(3):
        jobs.enqueue(db, "test.worker_echo", {"n": n})
    db.commit()

    w = worker_mod.Worker("loop-worker")
    w.settings = w.settings.model_copy(update={"worker_poll_seconds": 0.01})
    real_run_once = w.run_once
    idle = {"n": 0}

    def run_once():
        ran = real_run_once()
        if not ran:
            idle["n"] += 1
            if idle["n"] >= 2:
                w.stop()
        return ran

    monkeypatch.setattr(w, "run_once", run_once)
    w.run()
    assert sorted(calls) == [0, 1, 2]
    db.expire_all()
    assert {j.status for j in db.scalars(select(Job).where(Job.type == "test.worker_echo"))} == {
        "done"}


def test_stop_from_signal_handler():
    w = worker_mod.Worker("w")
    w.stop(signal.SIGTERM, None)
    assert w._stop.is_set()
    w.run()  # returns immediately once stopped
