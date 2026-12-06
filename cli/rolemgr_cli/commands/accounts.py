"""``rolemgr accounts``: discovered cloud accounts."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any

import typer
from rich.markup import escape

from rolemgr_cli import resolve
from rolemgr_cli.commands.jobs import wait_and_report
from rolemgr_cli.render import emit, emit_list, is_json, out, print_json
from rolemgr_cli.render.tables import account_detail, accounts_table, principals_table
from rolemgr_cli.state import get_client

app = typer.Typer(help="Browse discovered accounts.", no_args_is_help=True)

AccountRef = Annotated[
    str, typer.Argument(metavar="NAME|ID", help="Account name, 12-digit AWS id, or ID.")
]
AllOpt = Annotated[bool, typer.Option("--all", help="Fetch every page.")]
LimitOpt = Annotated[int, typer.Option("--limit", min=1, max=200, help="Page size.")]


class PrincipalType(StrEnum):
    user = "user"
    role = "role"
    group = "group"


def _list(path: str, params: dict[str, Any], all_pages: bool, limit: int) -> tuple[list, Any]:
    client = get_client()
    if all_pages:
        return client.list_all(path, params), None
    page = client.get(path, **params, limit=limit)
    return page.get("items", []), page.get("next_cursor")


@app.command("list")
def list_accounts(
    connection: Annotated[
        str | None, typer.Option("--connection", help="Connection name or ID.")
    ] = None,
    environment: Annotated[
        str | None,
        typer.Option("--environment", help="Environment name, or 'unclassified'."),
    ] = None,
    limit: LimitOpt = 50,
    all_pages: AllOpt = False,
) -> None:
    """List accounts."""
    params: dict[str, Any] = {"environment": environment}
    if connection:
        params["connection_id"] = resolve.connection_id(get_client(), connection)
    items, cursor = _list("/accounts", params, all_pages, limit)
    emit_list(items, cursor, accounts_table, empty="No accounts found.")


@app.command("show")
def show(ref: AccountRef) -> None:
    """Show one account."""
    client = get_client()
    emit(client.get(f"/accounts/{resolve.account_id(client, ref)}"), account_detail)


@app.command("set-env")
def set_env(
    ref: AccountRef,
    environment: Annotated[
        str, typer.Argument(metavar="ENV|none", help="Environment name, or 'none' to use rules.")
    ],
) -> None:
    """Pin an account to an environment, or 'none' to hand it back to the rules."""
    client = get_client()
    value = None if environment.lower() == "none" else environment
    account = client.patch(f"/accounts/{resolve.account_id(client, ref)}", {"environment": value})

    def render(a: dict[str, Any]) -> None:
        name = escape(str(a.get("name")))
        env = escape(str(a.get("environment_name") or "unclassified"))
        how = "manually" if a.get("environment_source") == "manual" else "by the rules"
        out.print(f"[green]✓[/green] {name} is now in [bold]{env}[/bold] ({how}).")

    emit(account, render)


@app.command("refresh")
def refresh(
    ref: AccountRef,
    wait: Annotated[bool, typer.Option("--wait", help="Wait for the snapshot job.")] = False,
) -> None:
    """Queue a fresh snapshot of an account."""
    client = get_client()
    data = client.post(f"/accounts/{resolve.account_id(client, ref)}/refresh")
    job_id = data["job_id"]
    if wait:
        wait_and_report(client, job_id)
    elif is_json():
        print_json(data)
    else:
        out.print(f"[green]✓[/green] Snapshot queued: job [bold]{escape(job_id)}[/bold]")
        out.print(f"[dim]Follow it with `rolemgr jobs wait {escape(job_id)}`.[/dim]")


@app.command("principals")
def principals(
    ref: AccountRef,
    type_: Annotated[
        PrincipalType | None, typer.Option("--type", help="user, role or group.")
    ] = None,
    q: Annotated[str | None, typer.Option("--q", help="Substring of the name.")] = None,
    limit: LimitOpt = 50,
    all_pages: AllOpt = False,
) -> None:
    """List IAM users, roles and groups in an account (from the last snapshot)."""
    account_id = resolve.account_id(get_client(), ref)
    params = {"type": type_.value if type_ else None, "q": q}
    items, cursor = _list(f"/accounts/{account_id}/principals", params, all_pages, limit)
    emit_list(items, cursor, principals_table, empty="No principals found.")
