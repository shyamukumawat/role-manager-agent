"""Shared fixtures for the CLI tests: isolated config dir, file token store, respx mocks."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import respx
from typer.testing import CliRunner

# Let test modules import small helper modules from this folder (e.g. ``chat_helpers``).
sys.path.insert(0, str(Path(__file__).parent))

SERVER = "https://rolemgr.test"
API = SERVER + "/api/v1"
NOW = "2026-12-06T10:30:00Z"


def _person(**over: Any) -> dict[str, Any]:
    p = {
        "id": "0193a5b0-0000-7000-8000-000000000001",
        "email": "carol@example.com",
        "display_name": "Carol",
        "kind": "human",
        "role": "super_admin",
        "status": "active",
        "has_login": True,
        "login_status": "active",
        "must_change_password": False,
        "last_login_at": NOW,
        "created_at": NOW,
        "created_by": None,
    }
    p.update(over)
    return p


def _tokens(**over: Any) -> dict[str, Any]:
    t = {
        "access_token": "access-1",
        "refresh_token": "refresh-1",
        "token_type": "bearer",
        "expires_in": 900,
        "must_change_password": False,
        "person": _person(),
    }
    t.update(over)
    return t


def _connection(**over: Any) -> dict[str, Any]:
    c = {
        "id": "0193a5b0-0000-7000-8000-0000000000c1",
        "provider": "aws",
        "name": "example-org",
        "type": "aws_org",
        "auth_method": "access_key",
        "management_account_id": "111111111111",
        "read_role_name": "RoleManagerRead",
        "write_role_name": "RoleManagerWrite",
        "region": "us-east-1",
        "status": "active",
        "last_verified_at": NOW,
        "last_error": None,
        "key_hint": "AKIA…7XQZ",
        "account_count": 3,
        "created_at": NOW,
        "created_by": "0193a5b0-0000-7000-8000-000000000001",
    }
    c.update(over)
    return c


def _account(**over: Any) -> dict[str, Any]:
    a = {
        "id": "0193a5b0-0000-7000-8000-0000000000a1",
        "connection_id": "0193a5b0-0000-7000-8000-0000000000c1",
        "connection_name": "example-org",
        "external_id": "222222222222",
        "name": "nonprod-account",
        "email": "aws-engg@example.com",
        "ou_path": "/Workloads/Engg",
        "tags": {"env": "nonprod"},
        "environment_id": "0193a5b0-0000-7000-8000-0000000000e1",
        "environment_name": "nonprod",
        "risk_level": "medium",
        "environment_source": "rule",
        "is_management": False,
        "status": "active",
        "last_discovered_at": NOW,
        "last_snapshot_at": None,
    }
    a.update(over)
    return a


def _job(**over: Any) -> dict[str, Any]:
    j = {
        "id": "0193a5b0-0000-7000-8000-0000000000b1",
        "type": "inventory.discover",
        "status": "queued",
        "attempts": 0,
        "max_attempts": 3,
        "last_error": None,
        "result": None,
        "created_at": NOW,
        "finished_at": None,
    }
    j.update(over)
    return j


def _error(code: str, message: str, details: dict | None = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details or {}}}


@pytest.fixture
def make() -> SimpleNamespace:
    """Contract-shaped object factories."""
    return SimpleNamespace(
        person=_person,
        tokens=_tokens,
        connection=_connection,
        account=_account,
        job=_job,
        error=_error,
    )


@pytest.fixture(autouse=True)
def cli_env(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    monkeypatch.setenv("ROLEMGR_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("ROLEMGR_TOKEN_STORE", "file")
    monkeypatch.setenv("COLUMNS", "250")
    monkeypatch.setenv("NO_COLOR", "1")
    for var in ("ROLEMGR_SERVER", "ROLEMGR_AWS_ACCESS_KEY_ID", "ROLEMGR_AWS_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(var, raising=False)
    # Never actually sleep while polling jobs.
    from rolemgr_cli.commands import jobs

    monkeypatch.setattr(jobs, "POLL_INTERVAL", 0)
    monkeypatch.setattr(jobs.time, "sleep", lambda _s: None)
    # Never wait between chat stream reconnects.
    from rolemgr_cli.chat import api as chat_api

    monkeypatch.setattr(chat_api, "RECONNECT_DELAYS", (0, 0, 0))
    return cfg


@pytest.fixture
def config_dir(cli_env):
    return cli_env


@pytest.fixture
def logged_in(config_dir):
    """A saved server and a token pair in the file store."""
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.json").write_text(json.dumps({"server": SERVER}))
    (config_dir / "tokens.json").write_text(
        json.dumps({SERVER: {"access_token": "access-1", "refresh_token": "refresh-1"}})
    )
    return config_dir


def stored_tokens(config_dir) -> dict[str, Any] | None:
    path = config_dir / "tokens.json"
    if not path.exists():
        return None
    return json.loads(path.read_text()).get(SERVER)


@pytest.fixture
def tokens_in(config_dir):
    return lambda: stored_tokens(config_dir)


@pytest.fixture
def api():
    with respx.mock(base_url=API, assert_all_called=False) as router:
        yield router


@pytest.fixture
def run():
    from rolemgr_cli.main import app

    runner = CliRunner()

    def _run(*args: str, input: str | None = None, env: dict[str, str] | None = None):
        return runner.invoke(app, list(args), input=input, env=env)

    return _run
