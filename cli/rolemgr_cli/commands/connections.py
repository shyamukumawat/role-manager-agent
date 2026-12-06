"""``rolemgr connections``: cloud provider registrations."""

from __future__ import annotations

import os
from enum import StrEnum
from typing import Annotated, Any

import typer
from rich.markup import escape

from rolemgr_cli import resolve
from rolemgr_cli.commands.jobs import wait_and_report, wait_for_job
from rolemgr_cli.render import emit, emit_list, is_json, out, print_json
from rolemgr_cli.render.tables import connection_detail, connections_table
from rolemgr_cli.state import get_client

app = typer.Typer(help="Manage cloud connections (AWS).", no_args_is_help=True)

ENV_KEY_ID = "ROLEMGR_AWS_ACCESS_KEY_ID"
ENV_SECRET = "ROLEMGR_AWS_SECRET_ACCESS_KEY"  # noqa: S105 - an env var name, not a secret

ConnRef = Annotated[str, typer.Argument(metavar="NAME|ID", help="Connection name or ID.")]
WaitOpt = Annotated[bool, typer.Option("--wait", help="Wait for the discovery job to finish.")]


class ConnectionType(StrEnum):
    aws_org = "aws_org"
    aws_account = "aws_account"


def _read_credentials() -> dict[str, str]:
    """Access key from env (automation) or prompts; the secret prompt is hidden."""
    key_id = os.environ.get(ENV_KEY_ID) or typer.prompt("AWS access key ID", err=True)
    secret = os.environ.get(ENV_SECRET) or typer.prompt(
        "AWS secret access key", hide_input=True, err=True
    )
    return {"access_key_id": key_id.strip(), "secret_access_key": secret.strip()}


def connection_body(
    name: str,
    type_: str,
    credentials: dict[str, str],
    *,
    region: str | None = None,
    read_role: str | None = None,
    write_role: str | None = None,
) -> dict[str, Any]:
    """The ``POST /connections`` body (Phase 1). Also used by the chat's credentials flow."""
    body: dict[str, Any] = {
        "provider": "aws",
        "name": name,
        "type": type_,
        "auth_method": "access_key",
        "credentials": credentials,
    }
    if region:
        body["region"] = region
    if read_role:
        body["read_role_name"] = read_role
    if write_role:
        body["write_role_name"] = write_role
    return body


@app.command("list")
def list_connections(
    all_pages: Annotated[bool, typer.Option("--all", help="Fetch every page.")] = False,
) -> None:
    """List connections."""
    client = get_client()
    if all_pages:
        items, cursor = client.list_all("/connections"), None
    else:
        page = client.get("/connections")
        items, cursor = page.get("items", []), page.get("next_cursor")
    emit_list(items, cursor, connections_table, empty="No connections yet.")


@app.command("show")
def show(ref: ConnRef) -> None:
    """Show one connection."""
    client = get_client()
    emit(client.get(f"/connections/{resolve.connection_id(client, ref)}"), connection_detail)


@app.command("add")
def add(
    name: Annotated[str, typer.Option("--name", help="Name (lowercase, digits, dashes).")],
    type_: Annotated[ConnectionType, typer.Option("--type", help="Connection type.")],
    region: Annotated[str | None, typer.Option("--region", help="AWS region.")] = None,
    read_role: Annotated[str | None, typer.Option("--read-role", help="Read role name.")] = None,
    write_role: Annotated[str | None, typer.Option("--write-role", help="Write role name.")] = None,
    wait: WaitOpt = False,
) -> None:
    """Register an AWS connection.

    The access key is read from $ROLEMGR_AWS_ACCESS_KEY_ID / $ROLEMGR_AWS_SECRET_ACCESS_KEY,
    or prompted for (the secret is hidden). Discovery starts automatically.
    """
    client = get_client()
    body = connection_body(
        name,
        type_.value,
        _read_credentials(),
        region=region,
        read_role=read_role,
        write_role=write_role,
    )
    data = client.post("/connections", json=body)
    job_id = data.get("discovery_job_id")
    if is_json():
        if wait and job_id:
            job = wait_for_job(client, job_id)
            print_json(data | {"job": job})
            if job.get("status") != "done":
                raise typer.Exit(1)
        else:
            print_json(data)
        return
    out.print(f"[green]✓[/green] Connection [bold]{escape(name)}[/bold] added and verified.")
    connection_detail(data.get("connection") or {})
    out.print(f"Discovery job: [bold]{escape(str(job_id))}[/bold]")
    if wait and job_id:
        wait_and_report(client, job_id)
    else:
        out.print(f"[dim]Follow it with `rolemgr jobs wait {escape(str(job_id))}`.[/dim]")


@app.command("verify")
def verify(ref: ConnRef) -> None:
    """Re-run the connection checks."""
    client = get_client()
    conn = client.post(f"/connections/{resolve.connection_id(client, ref)}/verify")

    def render(c: dict[str, Any]) -> None:
        if c.get("status") == "error":
            out.print(f"[red]✗ Verification failed for {escape(str(c.get('name')))}.[/red]")
        else:
            out.print(f"[green]✓[/green] {escape(str(c.get('name')))} verified.")
        connection_detail(c)

    emit(conn, render)
    if conn.get("status") == "error":
        raise typer.Exit(1)


@app.command("rotate")
def rotate(ref: ConnRef) -> None:
    """Replace the connection's access key (same AWS account only)."""
    client = get_client()
    cid = resolve.connection_id(client, ref)
    conn = client.post(f"/connections/{cid}/rotate-credentials", json=_read_credentials())
    emit(
        conn,
        lambda c: (
            out.print(f"[green]✓[/green] Credentials rotated for {escape(str(c.get('name')))}."),
            connection_detail(c),
        ),
    )


def _set_status(ref: str, status: str) -> None:
    client = get_client()
    conn = client.patch(f"/connections/{resolve.connection_id(client, ref)}", {"status": status})
    emit(
        conn,
        lambda c: out.print(
            f"[green]✓[/green] Connection {escape(str(c.get('name')))} is now {c.get('status')}."
        ),
    )


@app.command("disable")
def disable(ref: ConnRef) -> None:
    """Disable a connection (skipped by discovery and snapshots)."""
    _set_status(ref, "disabled")


@app.command("enable")
def enable(ref: ConnRef) -> None:
    """Re-enable a connection."""
    _set_status(ref, "active")


@app.command("discover")
def discover(ref: ConnRef, wait: WaitOpt = False) -> None:
    """Queue account discovery for a connection."""
    client = get_client()
    data = client.post(f"/connections/{resolve.connection_id(client, ref)}/discover")
    job_id = data["job_id"]
    if wait:
        wait_and_report(client, job_id)
    elif is_json():
        print_json(data)
    else:
        out.print(f"[green]✓[/green] Discovery queued: job [bold]{escape(job_id)}[/bold]")
        out.print(f"[dim]Follow it with `rolemgr jobs wait {escape(job_id)}`.[/dim]")
