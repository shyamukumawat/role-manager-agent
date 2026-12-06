"""The secure credentials flow (docs/api/phase2.md, "Secure credentials flow").

The model asks for AWS credentials with a ``credentials_request`` event. The keys are typed in
the operator's own terminal (the secret with hidden input) and sent **only** to
``POST /connections``. The chat gets a ``connection_result`` event that holds no secret.
"""

from __future__ import annotations

import sys
from typing import Any

import click
import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

from rolemgr_cli.client import ApiClient
from rolemgr_cli.commands.connections import connection_body
from rolemgr_cli.errors import ApiError, CliError, NotLoggedIn
from rolemgr_cli.render.errors import render_exception

USER_CANCELLED = "user_cancelled"
NETWORK_ERROR = "network_error"


def stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def prompt_visible(label: str) -> str:
    return typer.prompt(label, err=True)


def prompt_hidden(label: str) -> str:
    """Hidden input: the secret is never echoed."""
    return typer.prompt(label, hide_input=True, err=True)


def connection_result(request: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """The event message for the chat. Only the keys the contract allows; never a secret."""
    event = {
        "kind": "connection_result",
        "request_id": request.get("request_id"),
        "connection_name": request.get("connection_name"),
        "ok": False,
        "connection_id": None,
        "error_code": None,
    }
    event.update({k: v for k, v in fields.items() if k in event})
    return event


def run_credentials_flow(
    client: ApiClient, request: dict[str, Any], console: Console
) -> dict[str, Any]:
    """Ask for the keys, register the connection, and return the ``connection_result``."""
    name = str(request.get("connection_name") or "")
    ctype = str(request.get("connection_type") or "aws_account")
    console.print(
        Panel(
            f"{escape(str(request.get('message') or 'The assistant needs AWS credentials.'))}\n\n"
            f"[dim]Connection:[/dim] [bold]{escape(name)}[/bold] [dim]({escape(ctype)})[/dim]\n"
            "[dim]The keys go straight to the rolemgr server, which verifies and stores them. "
            "The assistant never sees them.[/dim]",
            title="AWS credentials needed",
            title_align="left",
            border_style="yellow",
        )
    )
    if not stdin_is_tty():
        console.print(
            "[yellow]Entering credentials needs an interactive terminal (the secret is typed "
            "with hidden input). Run `rolemgr chat` in a regular terminal and ask again.[/yellow]"
        )
        return connection_result(request, error_code=USER_CANCELLED)

    try:
        key_id = prompt_visible("AWS Access Key ID").strip()
        secret = prompt_hidden("AWS Secret Access Key (hidden)").strip()
    except (KeyboardInterrupt, EOFError, click.Abort):
        console.print("\n[yellow]Cancelled. No credentials were sent.[/yellow]")
        return connection_result(request, error_code=USER_CANCELLED)
    if not key_id or not secret:
        console.print("[yellow]Both keys are needed. No credentials were sent.[/yellow]")
        return connection_result(request, error_code=USER_CANCELLED)

    body = connection_body(name, ctype, {"access_key_id": key_id, "secret_access_key": secret})
    try:
        with console.status("[dim]Verifying the credentials with AWS…[/dim]", spinner="dots"):
            data = client.post("/connections", json=body)
    except KeyboardInterrupt:
        console.print("\n[yellow]Cancelled.[/yellow]")
        return connection_result(request, error_code=USER_CANCELLED)
    except NotLoggedIn:
        raise
    except ApiError as exc:
        render_exception(exc)
        return connection_result(request, error_code=exc.code)
    except CliError as exc:
        render_exception(exc)
        return connection_result(request, error_code=NETWORK_ERROR)
    finally:
        # Drop our references to the secret as soon as the request is done.
        body["credentials"].clear()
        del secret, body

    conn = data.get("connection") or {}
    console.print(
        f"[green]✓[/green] Connection [bold]{escape(str(conn.get('name') or name))}[/bold] "
        "added and verified. Discovery has started."
    )
    return connection_result(request, ok=True, connection_id=conn.get("id"))
