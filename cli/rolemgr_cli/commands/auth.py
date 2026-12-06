"""``login``, ``logout``, ``whoami``, ``change-password``."""

from __future__ import annotations

import contextlib
from typing import Annotated, Any

import typer
from rich.markup import escape

from rolemgr_cli.auth_store import set_current_server
from rolemgr_cli.client import ApiClient
from rolemgr_cli.errors import ApiError, CliError, NotLoggedIn
from rolemgr_cli.render import emit, emit_ok, err, is_json, out, print_json, role
from rolemgr_cli.render.tables import person_detail
from rolemgr_cli.state import get_client, resolve_server

MAX_PASSWORD_ATTEMPTS = 3


def _prompt_new_password(client: ApiClient, current_password: str) -> None:
    """Prompt (hidden, confirmed) for a new password and call change-password.

    Re-prompts on ``weak_password`` a few times, since the server enforces the policy.
    """
    for attempt in range(1, MAX_PASSWORD_ATTEMPTS + 1):
        new = typer.prompt(
            "New password (min. 12 characters)", hide_input=True, confirmation_prompt=True, err=True
        )
        try:
            client.post(
                "/auth/change-password",
                json={"current_password": current_password, "new_password": new},
            )
            return
        except ApiError as exc:
            if exc.code != "weak_password" or attempt == MAX_PASSWORD_ATTEMPTS:
                raise
            err.print(f"[red]{escape(exc.message)}[/red] [dim]({exc.code})[/dim] Try again.")


def _whoami_line(person: dict[str, Any], server: str) -> str:
    name = escape(person.get("display_name") or person.get("email") or "?")
    email = escape(person.get("email") or "")
    return (
        f"Logged in to [bold]{escape(server)}[/bold] as [bold]{name}[/bold] <{email}> "
        f"(role: {role(person.get('role'))})"
    )


def login(
    server: Annotated[
        str | None, typer.Option("--server", help="Server URL (saved as the default).")
    ] = None,
    email: Annotated[str | None, typer.Option("--email", "-e", help="Your email.")] = None,
) -> None:
    """Sign in and save the session for this server."""
    url = resolve_server(server)
    if not url:
        url = resolve_server(typer.prompt("Server URL", err=True))
    assert url is not None
    if not email:
        email = typer.prompt("Email", err=True)
    password = typer.prompt("Password", hide_input=True, err=True)

    client = get_client(url)
    data = client.post(
        "/auth/login",
        json={"email": email.strip(), "password": password, "client": "cli"},
        auth=False,
    )
    client.save_tokens(data)
    set_current_server(url)
    person = dict(data.get("person") or {})

    if data.get("must_change_password"):
        err.print("[yellow]You must choose a new password before continuing.[/yellow]")
        _prompt_new_password(client, password)
        person["must_change_password"] = False
        err.print("[green]✓[/green] Password changed.")

    if is_json():
        print_json(client.get("/me"))
    else:
        out.print(_whoami_line(person, url))


def logout() -> None:
    """Sign out of the current server and forget the stored tokens."""
    client = get_client()
    tokens = client.tokens
    if not tokens:
        emit_ok(f"Not logged in to {client.server}.")
        return
    try:
        # The session may already be dead server-side; forget it locally regardless.
        with contextlib.suppress(ApiError, CliError):
            client.post("/auth/logout", json={"refresh_token": tokens.get("refresh_token")})
    finally:
        client.clear_tokens()
    emit_ok(f"Logged out of {client.server}.")


def whoami() -> None:
    """Show who you are, your role and your capabilities."""
    client = get_client()
    me = client.get("/me")

    def render(p: dict[str, Any]) -> None:
        out.print(_whoami_line(p, client.server))
        person_detail(p)
        if p.get("must_change_password"):
            err.print(
                "[yellow]You must change your password: run `rolemgr change-password`.[/yellow]"
            )

    emit(me, render)


def change_password() -> None:
    """Change your password (other sessions are signed out)."""
    client = get_client()
    if not client.tokens:
        raise NotLoggedIn(f"You are not logged in to {client.server}.")
    current = typer.prompt("Current password", hide_input=True, err=True)
    _prompt_new_password(client, current)
    emit_ok("Password changed. Your other sessions were signed out.")


def register(app: typer.Typer) -> None:
    app.command("login")(login)
    app.command("logout")(logout)
    app.command("whoami")(whoami)
    app.command("change-password")(change_password)
