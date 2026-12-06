"""Token store, config and formatting helpers."""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime

from rolemgr_cli import auth_store
from rolemgr_cli.auth_store import TokenStore, normalize_server
from rolemgr_cli.render.fmt import relative_time


def test_file_store_roundtrip_and_permissions(config_dir):
    store = TokenStore("file")
    store.set("https://a.test", {"access_token": "a", "refresh_token": "r"})
    store.set("https://b.test", {"access_token": "b", "refresh_token": "s"})
    assert store.get("https://a.test") == {"access_token": "a", "refresh_token": "r"}
    assert stat.S_IMODE(os.stat(config_dir / "tokens.json").st_mode) == 0o600
    store.clear("https://a.test")
    assert store.get("https://a.test") is None
    assert store.get("https://b.test")["access_token"] == "b"


def test_keyring_used_when_available(config_dir, monkeypatch):
    import keyring

    saved: dict = {}
    monkeypatch.setattr(keyring, "get_password", lambda svc, user: saved.get((svc, user)))
    monkeypatch.setattr(
        keyring, "set_password", lambda svc, user, pw: saved.__setitem__((svc, user), pw)
    )
    monkeypatch.setattr(keyring, "delete_password", lambda svc, user: saved.pop((svc, user)))
    store = TokenStore("auto")
    store.set("https://a.test", {"access_token": "a", "refresh_token": "r"})
    assert ("rolemgr", "https://a.test") in saved
    assert not (config_dir / "tokens.json").exists()
    assert store.get("https://a.test")["refresh_token"] == "r"
    store.clear("https://a.test")
    assert store.get("https://a.test") is None


def test_keyring_failure_falls_back_to_file(config_dir, monkeypatch):
    import keyring

    def broken(*_a, **_k):
        raise RuntimeError("no keyring backend")

    monkeypatch.setattr(keyring, "get_password", broken)
    monkeypatch.setattr(keyring, "set_password", broken)
    monkeypatch.setattr(keyring, "delete_password", broken)
    store = TokenStore("auto")
    store.set("https://a.test", {"access_token": "a", "refresh_token": "r"})
    assert (config_dir / "tokens.json").exists()
    assert store.get("https://a.test")["access_token"] == "a"
    store.clear("https://a.test")
    assert store.get("https://a.test") is None


def test_config_dir_and_server(config_dir):
    assert auth_store.config_dir() == config_dir
    assert auth_store.get_current_server() is None
    auth_store.set_current_server("https://x.test")
    assert auth_store.get_current_server() == "https://x.test"


def test_normalize_server():
    assert normalize_server("https://x.test/") == "https://x.test"
    assert normalize_server("https://x.test/api/v1") == "https://x.test"
    assert normalize_server("x.test") == "https://x.test"
    assert normalize_server("localhost:8000") == "http://localhost:8000"


def test_relative_time():
    now = datetime(2026, 12, 6, 10, 30, tzinfo=UTC)
    assert relative_time("2026-12-06T10:18:00Z", now=now) == "12 min ago"
    assert relative_time("2026-12-06T10:29:50Z", now=now) == "just now"
    assert relative_time("2026-12-06T07:30:00Z", now=now) == "3 h ago"
    assert relative_time("2026-12-04T10:30:00Z", now=now) == "2 days ago"
    assert relative_time("2026-12-06T10:45:00Z", now=now) == "in 15 min"
    assert "never" in relative_time(None, now=now)
