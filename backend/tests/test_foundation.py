"""Tests for the shared foundation: health, errors, ids, audit chain, jobs, pagination."""

from src.audit.models import AuditEvent
from src.audit.service import record, verify_chain
from src.common.ids import uuid7
from src.jobs import service as jobs
from src.jobs.models import Job


def test_health(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    r = client.get("/readyz")
    assert r.status_code == 200 and r.json()["database"] == "ok"


def test_unknown_route_uses_error_shape(client):
    r = client.get("/api/v1/nope")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"


def test_uuid7_is_time_ordered():
    ids = [uuid7() for _ in range(2000)]
    assert ids == sorted(ids)
    assert all(i.version == 7 for i in ids)


def test_audit_chain_detects_tampering(db, login_as):
    user = login_as("super_admin")
    for n in range(3):
        record(db, actor=user, action="thing.done", details={"n": n, "password": "x"})
    db.commit()
    assert verify_chain(db) == (True, 3, None)
    second = db.query(AuditEvent).order_by(AuditEvent.id).all()[1]
    assert second.details["password"] == "[REDACTED]"
    second.details = {"n": 999}
    db.commit()
    ok, _, broken = verify_chain(db)
    assert not ok and broken == second.id


def test_audit_api_scoping(client, db, login_as):
    admin = login_as("admin", email="a@example.com")
    record(db, actor=admin, action="mine")
    record(db, actor_type="system", action="not.mine")
    db.commit()
    items = client.get("/api/v1/audit").json()["items"]
    assert [i["action"] for i in items] == ["mine"]
    assert client.get("/api/v1/audit/verify").status_code == 403
    login_as("super_admin")
    assert len(client.get("/api/v1/audit").json()["items"]) == 2
    assert client.get("/api/v1/audit/verify").json()["ok"] is True


def test_requires_auth_by_default(client):
    r = client.get("/api/v1/audit")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_token"


def test_job_runs_and_retries(db, client, login_as):
    calls = {"n": 0}

    @jobs.handler("test.flaky")
    def _flaky(_db, payload):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return {"echo": payload["x"]}

    job = jobs.enqueue(db, "test.flaky", {"x": 1})
    db.commit()
    assert jobs.run_next("w1") is True
    db.refresh(job)
    assert job.status == "queued" and job.attempts == 1 and "boom" in job.last_error
    job.run_after = job.created_at  # skip the backoff
    db.commit()
    assert jobs.run_next("w1") is True
    db.refresh(job)
    assert job.status == "done" and job.result == {"echo": 1}

    login_as("viewer")
    body = client.get(f"/api/v1/jobs/{job.id}").json()
    assert body["status"] == "done" and body["result"] == {"echo": 1}
    assert db.query(Job).count() == 1
