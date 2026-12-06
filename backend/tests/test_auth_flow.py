"""Real token flow: login, lockout, rate limit, refresh rotation + reuse, logout, password change,
/me. Does NOT use `login_as`."""

import hashlib
import json
from datetime import timedelta

import jwt
import pytest
from sqlalchemy import select

from src.audit.models import AuditEvent
from src.audit.service import verify_chain
from src.auth.models import AppLogin, AuthSession
from src.auth.passwords import hash_password
from src.auth.ratelimit import SlidingWindowLimiter, login_limiter
from src.common.capabilities import capabilities_for
from src.common.time import utcnow
from src.config import get_settings
from src.people.models import Person

PW = "correct-horse-battery-staple"


@pytest.fixture(autouse=True)
def _reset_limiter():
    login_limiter.reset()
    yield
    login_limiter.reset()


def make_person(db, email, role="super_admin", *, password=PW, must_change=False, login=True,
                login_status="active", status="active"):
    person = Person(email=email, display_name=email.split("@")[0], role=role, status=status)
    db.add(person)
    db.flush()
    if login:
        db.add(AppLogin(person_id=person.id, password_hash=hash_password(password),
                        status=login_status, must_change_password=must_change))
    db.commit()
    return person


def do_login(client, email, password=PW, *, reset=True, client_kind="cli"):
    if reset:
        login_limiter.reset()
    return client.post("/api/v1/auth/login",
                       json={"email": email, "password": password, "client": client_kind})


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def actions(db):
    db.expire_all()
    return [e.action for e in db.scalars(select(AuditEvent).order_by(AuditEvent.id))]


# --- login --------------------------------------------------------------------------------

def test_login_success_returns_tokens_and_stores_only_hash(client, db):
    p = make_person(db, "carol@example.com")
    r = do_login(client, "Carol@Example.com")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "bearer" and body["expires_in"] == 900
    assert body["must_change_password"] is False
    assert body["person"]["email"] == "carol@example.com"
    assert body["person"]["has_login"] is True and body["person"]["login_status"] == "active"
    assert body["person"]["last_login_at"].endswith(("Z", "+00:00"))

    claims = jwt.decode(body["access_token"], get_settings().jwt_secret, algorithms=["HS256"])
    assert claims["sub"] == str(p.id) and "sid" in claims and "exp" in claims

    sess = db.scalars(select(AuthSession)).one()
    raw = body["refresh_token"]
    assert len(raw) >= 64
    assert sess.token_hash == hashlib.sha256(raw.encode()).hexdigest()
    assert sess.client == "cli" and sess.revoked_at is None
    assert actions(db) == ["auth.login_succeeded"]


@pytest.mark.parametrize("case", ["wrong_pw", "unknown", "no_login", "disabled", "offboarded"])
def test_login_failures_are_generic(client, db, case):
    if case == "no_login":
        make_person(db, "u@example.com", login=False)
    elif case == "disabled":
        make_person(db, "u@example.com", login_status="disabled")
    elif case == "offboarded":
        make_person(db, "u@example.com", status="offboarded")
    elif case == "wrong_pw":
        make_person(db, "u@example.com")
    password = "wrong-password-123" if case == "wrong_pw" else PW
    r = do_login(client, "u@example.com" if case != "unknown" else "ghost@example.com", password)
    assert r.status_code == 401
    err = r.json()["error"]
    assert err["code"] == "invalid_credentials"
    assert err["message"] == "Invalid email or password"
    assert actions(db) == ["auth.login_failed"]


def test_lockout_after_max_failures(client, db):
    make_person(db, "lock@example.com")
    for _ in range(4):
        assert do_login(client, "lock@example.com", "nope-nope-nope").status_code == 401
    r = do_login(client, "lock@example.com", "nope-nope-nope")
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "account_locked"
    assert r.json()["error"]["details"]["locked_until"]

    # Even the right password is refused while locked.
    r = do_login(client, "lock@example.com")
    assert r.status_code == 403 and r.json()["error"]["code"] == "account_locked"
    assert "auth.account_locked" in actions(db)

    login = db.scalars(select(AppLogin)).one()
    assert login.failed_attempts == 5
    login.locked_until = utcnow() - timedelta(seconds=1)  # lock expired
    db.commit()
    r = do_login(client, "lock@example.com")
    assert r.status_code == 200
    db.refresh(login)
    assert login.failed_attempts == 0 and login.locked_until is None


def test_successful_login_resets_failure_count(client, db):
    make_person(db, "u@example.com")
    for _ in range(3):
        do_login(client, "u@example.com", "bad-bad-bad-bad")
    assert do_login(client, "u@example.com").status_code == 200
    assert db.scalars(select(AppLogin)).one().failed_attempts == 0


def test_rate_limit_per_email(client, db):
    make_person(db, "rl@example.com")
    login_limiter.reset()
    for _ in range(5):
        r = do_login(client, "rl@example.com", "wrong", reset=False)
        assert r.status_code in (401, 403)
    r = do_login(client, "rl@example.com", reset=False)
    assert r.status_code == 429 and r.json()["error"]["code"] == "rate_limited"


def test_rate_limit_per_ip(client, db):
    login_limiter.reset()
    for n in range(5):
        assert do_login(client, f"x{n}@example.com", reset=False).status_code == 401
    r = do_login(client, "another@example.com", reset=False)
    assert r.status_code == 429 and r.json()["error"]["code"] == "rate_limited"


def test_sliding_window_expires_and_resets():
    now = [0.0]
    lim = SlidingWindowLimiter(60, clock=lambda: now[0])
    assert all(lim.hit(["k"], 2) for _ in range(2))
    assert not lim.hit(["k"], 2)
    now[0] = 61
    assert lim.hit(["k"], 2)
    lim.reset()
    assert lim.hit(["k"], 1)


# --- tokens -------------------------------------------------------------------------------

@pytest.mark.parametrize("header", [None, "Bearer garbage", "Basic abc"])
def test_bad_or_missing_token(client, header):
    r = client.get("/api/v1/me", headers={"Authorization": header} if header else {})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_token"


def test_expired_access_token(client, db):
    p = make_person(db, "e@example.com")
    tok = jwt.encode({"sub": str(p.id), "typ": "access", "exp": utcnow() - timedelta(seconds=5)},
                     get_settings().jwt_secret, algorithm="HS256")
    r = client.get("/api/v1/me", headers=bearer(tok))
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_token"


def test_token_signed_with_other_secret_rejected(client, db):
    p = make_person(db, "e@example.com")
    tok = jwt.encode({"sub": str(p.id), "typ": "access", "exp": utcnow() + timedelta(minutes=5)},
                     "some-other-secret-some-other-secret", algorithm="HS256")
    assert client.get("/api/v1/me", headers=bearer(tok)).status_code == 401


def test_disabled_or_offboarded_person_token_rejected(client, db):
    p = make_person(db, "d@example.com")
    access = do_login(client, "d@example.com").json()["access_token"]
    assert client.get("/api/v1/me", headers=bearer(access)).status_code == 200
    db.get(AppLogin, p.id).status = "disabled"
    db.commit()
    r = client.get("/api/v1/me", headers=bearer(access))
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_token"
    db.get(AppLogin, p.id).status = "active"
    db.get(Person, p.id).status = "offboarded"
    db.commit()
    assert client.get("/api/v1/me", headers=bearer(access)).status_code == 401


def test_refresh_rotates_token(client, db):
    make_person(db, "r@example.com")
    first = do_login(client, "r@example.com").json()
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert r.status_code == 200, r.text
    second = r.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert second["person"]["email"] == "r@example.com"
    # The new access token works, and so does the old one (same logical session).
    assert client.get("/api/v1/me", headers=bearer(second["access_token"])).status_code == 200
    assert client.get("/api/v1/me", headers=bearer(first["access_token"])).status_code == 200
    rows = db.scalars(select(AuthSession).order_by(AuthSession.created_at)).all()
    assert len(rows) == 2 and rows[0].family_id == rows[1].family_id
    assert rows[0].revoked_reason == "rotated" and rows[0].replaced_by_id == rows[1].id
    third = client.post("/api/v1/auth/refresh", json={"refresh_token": second["refresh_token"]})
    assert third.status_code == 200


def test_refresh_reuse_revokes_everything(client, db):
    make_person(db, "reuse@example.com")
    a = do_login(client, "reuse@example.com").json()
    other = do_login(client, "reuse@example.com", client_kind="web").json()  # a second session
    b = client.post("/api/v1/auth/refresh", json={"refresh_token": a["refresh_token"]}).json()

    r = client.post("/api/v1/auth/refresh", json={"refresh_token": a["refresh_token"]})
    assert r.status_code == 401 and r.json()["error"]["code"] == "refresh_token_reused"

    # Everything is dead now: the rotated-to token, the other session, and the access tokens.
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": b["refresh_token"]})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_refresh_token"
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": other["refresh_token"]})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_refresh_token"
    for tok in (a["access_token"], b["access_token"], other["access_token"]):
        assert client.get("/api/v1/me", headers=bearer(tok)).status_code == 401
    db.expire_all()
    assert all(s.revoked_at is not None for s in db.scalars(select(AuthSession)))
    assert "auth.refresh_reuse_detected" in actions(db)


def test_refresh_unknown_and_expired(client, db):
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": "nope"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_refresh_token"
    make_person(db, "x@example.com")
    tok = do_login(client, "x@example.com").json()["refresh_token"]
    sess = db.scalars(select(AuthSession)).one()
    sess.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": tok})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_refresh_token"


def test_refresh_refused_for_disabled_login(client, db):
    p = make_person(db, "x@example.com")
    tok = do_login(client, "x@example.com").json()["refresh_token"]
    db.get(AppLogin, p.id).status = "disabled"
    db.commit()
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": tok})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_refresh_token"


def test_logout(client, db):
    make_person(db, "lo@example.com")
    s1 = do_login(client, "lo@example.com").json()
    s2 = do_login(client, "lo@example.com").json()
    r = client.post("/api/v1/auth/logout", json={"refresh_token": s1["refresh_token"]},
                    headers=bearer(s1["access_token"]))
    assert r.status_code == 204
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": s1["refresh_token"]})
    assert r.json()["error"]["code"] == "invalid_refresh_token"
    assert client.get("/api/v1/me", headers=bearer(s1["access_token"])).status_code == 401
    # Other session unaffected; unknown / already-revoked tokens are still 204.
    h2 = bearer(s2["access_token"])
    assert client.get("/api/v1/me", headers=h2).status_code == 200
    for tok in ("unknown", s1["refresh_token"]):
        r = client.post("/api/v1/auth/logout", json={"refresh_token": tok}, headers=h2)
        assert r.status_code == 204
    assert client.get("/api/v1/me", headers=h2).status_code == 200
    assert actions(db).count("auth.logout") == 1
    # Logout needs an access token.
    assert client.post("/api/v1/auth/logout", json={"refresh_token": "x"}).status_code == 401


def test_cannot_logout_someone_elses_session(client, db):
    make_person(db, "a@example.com")
    make_person(db, "b@example.com")
    a = do_login(client, "a@example.com").json()
    b = do_login(client, "b@example.com").json()
    r = client.post("/api/v1/auth/logout", json={"refresh_token": b["refresh_token"]},
                    headers=bearer(a["access_token"]))
    assert r.status_code == 204
    assert client.post("/api/v1/auth/refresh",
                       json={"refresh_token": b["refresh_token"]}).status_code == 200


# --- password change ----------------------------------------------------------------------

def test_forced_password_change_flow(client, db):
    make_person(db, "new@example.com", role="admin", must_change=True)
    other = do_login(client, "new@example.com").json()
    body = do_login(client, "new@example.com").json()
    assert body["must_change_password"] is True
    h = bearer(body["access_token"])

    r = client.get("/api/v1/people", headers=h)
    assert r.status_code == 403 and r.json()["error"]["code"] == "password_change_required"
    me = client.get("/api/v1/me", headers=h)
    assert me.status_code == 200 and me.json()["must_change_password"] is True

    url = "/api/v1/auth/change-password"
    r = client.post(url, json={"current_password": "wrong-wrong-wrong", "new_password": "x" * 20},
                    headers=h)
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_credentials"
    r = client.post(url, json={"current_password": PW, "new_password": "short"}, headers=h)
    assert r.status_code == 422 and r.json()["error"]["code"] == "weak_password"
    r = client.post(url, json={"current_password": PW, "new_password": PW}, headers=h)
    assert r.status_code == 422 and r.json()["error"]["code"] == "weak_password"

    new_pw = "a-much-better-password-42"
    r = client.post(url, json={"current_password": PW, "new_password": new_pw}, headers=h)
    assert r.status_code == 204
    assert client.get("/api/v1/people", headers=h).status_code == 200
    assert client.get("/api/v1/me", headers=h).json()["must_change_password"] is False
    # Other sessions are revoked; this one survives.
    assert client.get("/api/v1/me", headers=bearer(other["access_token"])).status_code == 401
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": other["refresh_token"]})
    assert r.status_code == 401
    assert client.post("/api/v1/auth/refresh",
                       json={"refresh_token": body["refresh_token"]}).status_code == 200
    assert do_login(client, "new@example.com").status_code == 401
    assert do_login(client, "new@example.com", new_pw).status_code == 200
    assert "auth.password_changed" in actions(db)


def test_logout_allowed_while_password_change_required(client, db):
    make_person(db, "m@example.com", must_change=True)
    body = do_login(client, "m@example.com").json()
    r = client.post("/api/v1/auth/logout", json={"refresh_token": body["refresh_token"]},
                    headers=bearer(body["access_token"]))
    assert r.status_code == 204


# --- /me ----------------------------------------------------------------------------------

@pytest.mark.parametrize("role", ["viewer", "admin", "super_admin"])
def test_me_capabilities(client, db, role):
    p = make_person(db, f"{role}@example.com", role=role)
    tok = do_login(client, f"{role}@example.com").json()["access_token"]
    body = client.get("/api/v1/me", headers=bearer(tok)).json()
    assert body["id"] == str(p.id) and body["role"] == role
    assert body["capabilities"] == sorted(capabilities_for(role))
    assert ("app.user.manage" in body["capabilities"]) == (role == "super_admin")


# --- audit --------------------------------------------------------------------------------

def test_audit_chain_valid_and_no_secrets(client, db):
    make_person(db, "aud@example.com")
    do_login(client, "aud@example.com", "wrong-wrong-wrong")
    body = do_login(client, "aud@example.com").json()
    new = client.post("/api/v1/auth/refresh", json={"refresh_token": body["refresh_token"]}).json()
    client.post("/api/v1/auth/refresh", json={"refresh_token": body["refresh_token"]})  # reuse
    ok, checked, broken = verify_chain(db)
    assert ok and broken is None and checked >= 3
    dump = json.dumps([e.details for e in db.scalars(select(AuditEvent))])
    for secret in (PW, "wrong-wrong-wrong", body["refresh_token"], new["refresh_token"],
                   body["access_token"]):
        assert secret not in dump
