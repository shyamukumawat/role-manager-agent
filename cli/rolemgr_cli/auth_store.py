"""Local state: the configured server (config.json) and tokens per server.

Tokens live in the OS keyring (service ``rolemgr``, one entry per server URL). If the keyring
is unavailable, or ``ROLEMGR_TOKEN_STORE=file`` is set, they go to
``<config dir>/tokens.json`` with mode 0600. The config dir is ``~/.config/rolemgr`` unless
``ROLEMGR_CONFIG_DIR`` is set.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from typing import Any

KEYRING_SERVICE = "rolemgr"


def config_dir() -> Path:
    override = os.environ.get("ROLEMGR_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "rolemgr"


def normalize_server(url: str) -> str:
    url = url.strip().rstrip("/")
    if url.endswith("/api/v1"):
        url = url[: -len("/api/v1")]
    if "://" not in url:
        local = url.startswith(("localhost", "127.0.0.1", "[::1]"))
        url = ("http://" if local else "https://") + url
    return url


def _ensure_dir() -> Path:
    d = config_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_private_json(path: Path, data: dict[str, Any]) -> None:
    _ensure_dir()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.chmod(path, 0o600)


# ---------------------------------------------------------------- config


def load_config() -> dict[str, Any]:
    return _read_json(config_dir() / "config.json")


def save_config(cfg: dict[str, Any]) -> None:
    _write_private_json(config_dir() / "config.json", cfg)


def get_current_server() -> str | None:
    return load_config().get("server")


def set_current_server(server: str) -> None:
    cfg = load_config()
    cfg["server"] = server
    save_config(cfg)


# ---------------------------------------------------------------- tokens


class TokenStore:
    """Stores ``{"access_token", "refresh_token"}`` per server URL."""

    def __init__(self, backend: str | None = None) -> None:
        self.backend = (backend or os.environ.get("ROLEMGR_TOKEN_STORE") or "auto").lower()

    # -- keyring helpers (return None when the keyring can't be used)

    def _use_keyring(self) -> bool:
        return self.backend in ("auto", "keyring")

    def _keyring_get(self, server: str) -> str | None:
        try:
            import keyring

            return keyring.get_password(KEYRING_SERVICE, server)
        except Exception:  # any keyring failure means "fall back to the file"
            return None

    def _keyring_set(self, server: str, value: str) -> bool:
        try:
            import keyring

            keyring.set_password(KEYRING_SERVICE, server, value)
            return True
        except Exception:
            return False

    def _keyring_delete(self, server: str) -> None:
        with contextlib.suppress(Exception):
            import keyring

            keyring.delete_password(KEYRING_SERVICE, server)

    # -- file helpers

    @property
    def file_path(self) -> Path:
        return config_dir() / "tokens.json"

    def _file_get(self, server: str) -> dict[str, Any] | None:
        entry = _read_json(self.file_path).get(server)
        return entry if isinstance(entry, dict) else None

    def _file_set(self, server: str, tokens: dict[str, Any]) -> None:
        data = _read_json(self.file_path)
        data[server] = tokens
        _write_private_json(self.file_path, data)

    def _file_delete(self, server: str) -> None:
        if not self.file_path.exists():
            return
        data = _read_json(self.file_path)
        if server in data:
            del data[server]
            _write_private_json(self.file_path, data)

    # -- public API

    def get(self, server: str) -> dict[str, Any] | None:
        if self._use_keyring():
            raw = self._keyring_get(server)
            if raw:
                with contextlib.suppress(json.JSONDecodeError):
                    value = json.loads(raw)
                    if isinstance(value, dict):
                        return value
        return self._file_get(server)

    def set(self, server: str, tokens: dict[str, Any]) -> None:
        if self._use_keyring() and self._keyring_set(server, json.dumps(tokens)):
            # Don't leave a stale copy behind in the file.
            self._file_delete(server)
            return
        self._file_set(server, tokens)

    def clear(self, server: str) -> None:
        if self._use_keyring():
            self._keyring_delete(server)
        self._file_delete(server)
