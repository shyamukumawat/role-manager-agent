"""People endpoints through the real token flow, plus the rank and last-super-admin rules."""

import json

import pytest
from sqlalchemy import select

from src.audit.models import AuditEvent
from src.audit.service import verify_chain
from src.auth.deps import CurrentUser
from src.auth.models import AppLogin
from src.auth.passwords import hash_password
from src.auth.ratelimit import login_limiter
from src.common import capabilities as caps
from src.common.errors import Forbidden
from src.common.time import utcnow
from src.people import service
from src.people.models import Person

PW = "correct-horse-battery-staple"


@pytest.fixture(autouse=True)
def _reset_limiter():
    login_limiter.reset()
    yield
    login_limiter.reset()


def make_person(db, email, role="super_admin", *, login=True):
    person = Person(email=email, display_name=email.split("@")[0], role=role)
    db.add(person)
    db.flush()
    if login:
        db.add(AppLogin(person_id=person.id, password_hash=hash_password(PW)))
    db.commit()
    return person


def login(client, email, password=PW):
    login_limiter.reset()
    r = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def headers_for(client, db, email, role="super_admin"):
    make_person(db, email, role)
    return {"Authorization": f"Bearer {login(client, email)['access_token']}"}


@pytest.fixture
def sa(client, db):
    return headers_for(client, db, "root@example.com")


def actions(db):
    db.expire_all()
    return [e.action for e in db.scalars(select(AuditEvent).order_by(AuditEvent.id))]


# --- create -------------------------------------------------------------------------------

def test_create_person_with_login(client, db, sa):
    r = client.post("/api/v1/people", headers=sa, json={
        "email": "Alice@Example.com", "display_name": "Alice", "role": "admin"})
    assert r.status_code == 201, r.text
    body = r.json()
    temp = body["temporary_password"]
    assert isinstance(temp, str) and len(temp) >= 16
    p = body["person"]
    assert p["email"] == "alice@example.com" and p["role"] == "admin"
    assert p["kind"] == "human" and p["status"] == "active"
    assert p["has_login"] is True and p["login_status"] == "active"
    assert p["must_change_password"] is True
    assert p["created_by"] is not None

    # Not stored in plaintext, and not audited.
    row = db.get(AppLogin, __import__("uuid").UUID(p["id"]))
    assert temp not in row.password_hash
    assert temp not in json.dumps([e.details for e in db.scalars(select(AuditEvent))])
    assert "person.created" in actions(db)

    # The temporary password works and forces a change.
    tokens = login(client, "alice@example.com", temp)
    assert tokens["must_change_password"] is True


def test_create_person_without_login(client, sa):
    r = client.post("/api/v1/people", headers=sa, json={
        "email": "v@example.com", "display_name": "V", "role": "viewer", "create_login": False})
    assert r.status_code == 201
    assert r.json()["temporary_password"] is None
    p = r.json()["person"]
    assert p["has_login"] is False and p["login_status"] is None
    assert p["must_change_password"] is False and p["last_login_at"] is None


def test_create_email_taken_case_insensitive(client, sa):
    body = {"email": "dup@example.com", "display_name": "D", "role": "viewer"}
    assert client.post("/api/v1/people", headers=sa, json=body).status_code == 201
    body["email"] = "DUP@example.com"
    r = client.post("/api/v1/people", headers=sa, json=body)
    assert r.status_code == 409 and r.json()["error"]["code"] == "email_taken"


def test_create_validation(client, sa):
    r = client.post("/api/v1/people", headers=sa, json={
        "email": "not-an-email", "display_name": "X", "role": "viewer"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    r = client.post("/api/v1/people", headers=sa, json={
        "email": "a@example.com", "display_name": "X", "role": "god"})
    assert r.status_code == 422


# --- read ---------------------------------------------------------------------------------

def test_list_filter_and_paginate(client, db):
    h = headers_for(client, db, "viewer1@example.com", role="viewer")  # viewers may read
    make_person(db, "alice@example.com", role="admin")
    make_person(db, "bob@example.com", role="viewer", login=False)
    bob = db.scalars(select(Person).where(Person.email == "bob@example.com")).one()
    bob.display_name = "Bobby Tables"
    db.commit()

    items = client.get("/api/v1/people", headers=h).json()["items"]
    assert len(items) == 3
    r = client.get("/api/v1/people", headers=h, params={"q": "TABLES"}).json()
    assert [i["email"] for i in r["items"]] == ["bob@example.com"]
    r = client.get("/api/v1/people", headers=h, params={"role": "admin"}).json()
    assert [i["email"] for i in r["items"]] == ["alice@example.com"]
    r = client.get("/api/v1/people", headers=h, params={"status": "offboarded"}).json()
    assert r["items"] == []
    r = client.get("/api/v1/people", headers=h, params={"q": "%"}).json()
    assert r["items"] == []  # LIKE wildcards are escaped

    seen, cursor = [], None
    while True:
        params = {"limit": 1} | ({"cursor": cursor} if cursor else {})
        page = client.get("/api/v1/people", headers=h, params=params).json()
        seen += [i["email"] for i in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert sorted(seen) == sorted(i["email"] for i in items)


def test_get_person(client, db, sa):
    target = make_person(db, "t@example.com", role="viewer")
    r = client.get(f"/api/v1/people/{target.id}", headers=sa)
    assert r.status_code == 200 and r.json()["email"] == "t@example.com"
    r = client.get("/api/v1/people/01900000-0000-7000-8000-000000000000", headers=sa)
    assert r.status_code == 404 and r.json()["error"]["code"] == "person_not_found"


# --- update -------------------------------------------------------------------------------

def test_update_name_and_role(client, db, sa):
    t = make_person(db, "t@example.com", role="viewer")
    r = client.patch(f"/api/v1/people/{t.id}", headers=sa,
                     json={"display_name": "Tee", "role": "admin"})
    assert r.status_code == 200
    assert r.json()["display_name"] == "Tee" and r.json()["role"] == "admin"
    ev = db.scalars(select(AuditEvent).where(AuditEvent.action == "person.updated")).one()
    assert ev.details["changes"]["role"] == {"from": "viewer", "to": "admin"}


def test_role_change_takes_effect_immediately(client, db, sa):
    t = make_person(db, "t@example.com", role="admin")
    th = {"Authorization": f"Bearer {login(client, 't@example.com')['access_token']}"}
    assert "inventory.refresh" in client.get("/api/v1/me", headers=th).json()["capabilities"]
    client.patch(f"/api/v1/people/{t.id}", headers=sa, json={"role": "viewer"})
    assert "inventory.refresh" not in client.get("/api/v1/me", headers=th).json()["capabilities"]


def test_disable_login_revokes_sessions_and_enable_clears_lockout(client, db, sa):
    t = make_person(db, "t@example.com", role="viewer")
    tokens = login(client, "t@example.com")
    th = {"Authorization": f"Bearer {tokens['access_token']}"}
    r = client.patch(f"/api/v1/people/{t.id}", headers=sa, json={"login_status": "disabled"})
    assert r.status_code == 200 and r.json()["login_status"] == "disabled"
    assert client.get("/api/v1/me", headers=th).status_code == 401
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert r.status_code == 401
    login_limiter.reset()
    r = client.post("/api/v1/auth/login", json={"email": "t@example.com", "password": PW})
    assert r.status_code == 401

    row = db.get(AppLogin, t.id)
    row.failed_attempts, row.locked_until = 5, utcnow().replace(year=2099)
    row.status = "active"
    db.commit()
    assert client.get(f"/api/v1/people/{t.id}", headers=sa).json()["login_status"] == "locked"
    r = client.patch(f"/api/v1/people/{t.id}", headers=sa, json={"login_status": "active"})
    assert r.json()["login_status"] == "active"
    db.refresh(row)
    assert row.failed_attempts == 0 and row.locked_until is None
    login(client, "t@example.com")


def test_login_status_without_login(client, db, sa):
    t = make_person(db, "nl@example.com", role="viewer", login=False)
    r = client.patch(f"/api/v1/people/{t.id}", headers=sa, json={"login_status": "active"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "no_login"
    r = client.post(f"/api/v1/people/{t.id}/reset-password", headers=sa)
    assert r.status_code == 422 and r.json()["error"]["code"] == "no_login"


def test_last_super_admin_guard(client, db, sa):
    me_id = client.get("/api/v1/me", headers=sa).json()["id"]
    for body in ({"role": "admin"}, {"login_status": "disabled"}):
        r = client.patch(f"/api/v1/people/{me_id}", headers=sa, json=body)
        assert r.status_code == 409 and r.json()["error"]["code"] == "last_super_admin"

    # A second super admin WITHOUT an active login doesn't count.
    other = make_person(db, "sa2@example.com", role="super_admin", login=False)
    r = client.patch(f"/api/v1/people/{me_id}", headers=sa, json={"role": "admin"})
    assert r.status_code == 409

    db.add(AppLogin(person_id=other.id, password_hash=hash_password(PW)))
    db.commit()
    r = client.patch(f"/api/v1/people/{me_id}", headers=sa, json={"role": "admin"})
    assert r.status_code == 200 and r.json()["role"] == "admin"
    # Now the other one is the last; demoting them is refused.
    h2 = {"Authorization": f"Bearer {login(client, 'sa2@example.com')['access_token']}"}
    r = client.patch(f"/api/v1/people/{other.id}", headers=h2, json={"login_status": "disabled"})
    assert r.status_code == 409


def test_role_not_assignable_rule(db):
    """Only super_admins hold app.user.manage today, so exercise the rank rule in the service
    with a hypothetical admin that has the capability."""
    real = make_person(db, "adm@example.com", role="admin")
    admin = CurrentUser.for_role("admin", email="adm@example.com")
    admin = CurrentUser(id=real.id, email=admin.email, display_name="adm", role="admin",
                        capabilities=admin.capabilities | {caps.APP_USER_MANAGE})
    for role in ("admin", "super_admin"):
        with pytest.raises(Forbidden) as exc:
            service.create_person(db, admin, email=f"{role}@example.com", display_name="x",
                                  role=role)
        assert exc.value.code == "role_not_assignable"
    person, _ = service.create_person(db, admin, email="v@example.com", display_name="v",
                                      role="viewer")
    with pytest.raises(Forbidden) as exc:
        service.update_person(db, admin, person.id, role="admin")
    assert exc.value.code == "role_not_assignable"

    root_row = make_person(db, "root@example.com")
    root = CurrentUser.for_role("super_admin", email="root@example.com", id=root_row.id)
    p2, _ = service.create_person(db, root, email="s@example.com", display_name="s",
                                  role="super_admin", create_login=False)
    assert p2.role == "super_admin"


# --- reset / revoke -----------------------------------------------------------------------

def test_reset_password(client, db, sa):
    t = make_person(db, "t@example.com", role="viewer")
    tokens = login(client, "t@example.com")
    row = db.get(AppLogin, t.id)
    row.failed_attempts = 3
    db.commit()
    r = client.post(f"/api/v1/people/{t.id}/reset-password", headers=sa)
    assert r.status_code == 200
    temp = r.json()["temporary_password"]
    assert len(temp) >= 16
    th = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert client.get("/api/v1/me", headers=th).status_code == 401
    login_limiter.reset()
    r = client.post("/api/v1/auth/login", json={"email": "t@example.com", "password": PW})
    assert r.status_code == 401
    new = login(client, "t@example.com", temp)
    assert new["must_change_password"] is True
    assert "person.password_reset" in actions(db)
    assert temp not in json.dumps([e.details for e in db.scalars(select(AuditEvent))])


def test_revoke_sessions(client, db, sa):
    t = make_person(db, "t@example.com", role="viewer")
    tokens = login(client, "t@example.com")
    r = client.post(f"/api/v1/people/{t.id}/revoke-sessions", headers=sa)
    assert r.status_code == 204 and r.content == b""
    th = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert client.get("/api/v1/me", headers=th).status_code == 401
    ev = db.scalars(select(AuditEvent).where(AuditEvent.action == "person.sessions_revoked")).one()
    assert ev.details["sessions_revoked"] == 1
    r = client.post("/api/v1/people/01900000-0000-7000-8000-000000000000/revoke-sessions",
                    headers=sa)
    assert r.status_code == 404


# --- authorization ------------------------------------------------------------------------

@pytest.mark.parametrize("role", ["viewer", "admin"])
def test_non_super_admin_cannot_manage_people(client, db, role):
    h = headers_for(client, db, f"{role}@example.com", role=role)
    target = make_person(db, "t@example.com", role="viewer")
    calls = [
        ("post", "/api/v1/people", {"email": "n@example.com", "display_name": "n",
                                    "role": "viewer"}),
        ("patch", f"/api/v1/people/{target.id}", {"display_name": "x"}),
        ("post", f"/api/v1/people/{target.id}/reset-password", None),
        ("post", f"/api/v1/people/{target.id}/revoke-sessions", None),
    ]
    for method, url, body in calls:
        r = client.request(method, url, headers=h, json=body)
        assert r.status_code == 403, url
        err = r.json()["error"]
        assert err["code"] == "insufficient_permissions"
        assert err["details"]["required"] == "app.user.manage"
    assert client.get("/api/v1/people", headers=h).status_code == 200


def test_people_requires_auth(client):
    assert client.get("/api/v1/people").status_code == 401


def test_audit_chain_after_people_mutations(client, db, sa):
    r = client.post("/api/v1/people", headers=sa, json={
        "email": "c@example.com", "display_name": "C", "role": "viewer"})
    pid = r.json()["person"]["id"]
    client.patch(f"/api/v1/people/{pid}", headers=sa, json={"role": "admin"})
    client.post(f"/api/v1/people/{pid}/reset-password", headers=sa)
    client.post(f"/api/v1/people/{pid}/revoke-sessions", headers=sa)
    acts = actions(db)
    for a in ("person.created", "person.updated", "person.password_reset",
              "person.sessions_revoked"):
        assert a in acts
    assert verify_chain(db)[0] is True
