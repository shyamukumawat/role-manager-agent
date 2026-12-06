"""rolemgr-server admin CLI (bootstrap + dev init-db)."""

from sqlalchemy import select
from typer.testing import CliRunner

from src.admin_cli import app
from src.audit.models import AuditEvent
from src.audit.service import verify_chain
from src.auth.models import AppLogin
from src.auth.ratelimit import login_limiter
from src.people.models import Person

runner = CliRunner()
PW = "bootstrap-password-123"


def _create(email="Root@Example.com", password=PW, extra=()):
    return runner.invoke(
        app,
        ["create-superadmin", "--email", email, "--name", "Root", "--password-stdin", *extra],
        input=password + "\n",
    )


def test_create_superadmin_then_refuse_second_run(db):
    result = _create()
    assert result.exit_code == 0, result.output
    assert PW not in result.output
    person = db.scalars(select(Person)).one()
    assert person.email == "root@example.com" and person.role == "super_admin"
    login = db.get(AppLogin, person.id)
    assert login.status == "active" and login.must_change_password is False
    assert PW not in login.password_hash

    ev = db.scalars(select(AuditEvent)).one()
    assert ev.action == "bootstrap.superadmin_created" and ev.actor_type == "system"
    assert ev.target_id == str(person.id)
    assert verify_chain(db)[0] is True

    again = _create(email="other@example.com")
    assert again.exit_code == 1
    assert "Refusing" in again.output
    db.expire_all()
    assert db.scalars(select(Person)).all() == [person]


def test_bootstrapped_admin_can_log_in(db, client):
    assert _create().exit_code == 0
    login_limiter.reset()
    r = client.post("/api/v1/auth/login", json={"email": "root@example.com", "password": PW})
    assert r.status_code == 200 and r.json()["must_change_password"] is False
    caps = client.get("/api/v1/me", headers={
        "Authorization": f"Bearer {r.json()['access_token']}"}).json()["capabilities"]
    assert "app.user.manage" in caps


def test_short_password_rejected(db):
    result = _create(password="short")
    assert result.exit_code == 2
    assert db.scalars(select(Person)).all() == []


def test_invalid_email_rejected(db):
    assert _create(email="nope").exit_code == 2
    assert db.scalars(select(Person)).all() == []


def test_prompted_password_with_confirmation(db):
    result = runner.invoke(
        app, ["create-superadmin", "--email", "p@example.com", "--name", "P"],
        input=f"{PW}\n{PW}\n",
    )
    assert result.exit_code == 0, result.output
    assert db.scalars(select(Person)).one().email == "p@example.com"


def test_init_db_warns_about_alembic(db):
    result = runner.invoke(app, ["init-db"])
    assert result.exit_code == 0, result.output
    assert "Alembic" in result.output
