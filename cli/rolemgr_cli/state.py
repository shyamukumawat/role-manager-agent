"""Global options (``--server``, ``--json``) and access to the API client."""

from __future__ import annotations

from dataclasses import dataclass

from rolemgr_cli.auth_store import TokenStore, get_current_server, normalize_server
from rolemgr_cli.client import ApiClient
from rolemgr_cli.errors import NotLoggedIn


@dataclass
class State:
    server_override: str | None = None
    json_output: bool = False


state = State()


def configure(server: str | None, json_output: bool) -> None:
    state.server_override = normalize_server(server) if server else None
    state.json_output = json_output


def resolve_server(explicit: str | None = None) -> str | None:
    if explicit:
        return normalize_server(explicit)
    if state.server_override:
        return state.server_override
    return get_current_server()


def get_client(server: str | None = None) -> ApiClient:
    url = resolve_server(server)
    if not url:
        raise NotLoggedIn(
            "No rolemgr server is configured.",
            hint="Run `rolemgr login --server https://rolemgr.example.com` first.",
        )
    return ApiClient(url, TokenStore())
