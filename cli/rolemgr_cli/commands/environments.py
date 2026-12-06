"""``rolemgr environments``."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any

import typer
from rich.markup import escape

from rolemgr_cli import resolve
from rolemgr_cli.errors import CliError
from rolemgr_cli.render import emit, emit_list, emit_ok, out
from rolemgr_cli.render.tables import environment_detail, environments_table
from rolemgr_cli.state import get_client

app = typer.Typer(help="Manage environments (prod, staging...).", no_args_is_help=True)

EnvRef = Annotated[str, typer.Argument(metavar="NAME|ID", help="Environment name or ID.")]


class Risk(StrEnum):
    low = "low"
    medium = "medium"
    high = "high"
    critical = "critical"


# ------------------------------------------------------------------ environments


@app.command("list")
def list_environments() -> None:
    """List environments."""
    page = get_client().get("/environments")
    emit_list(
        page.get("items", []),
        page.get("next_cursor"),
        environments_table,
        empty="No environments yet.",
    )


@app.command("add")
def add(
    name: Annotated[str, typer.Argument(help="Name (lowercase, digits, dashes).")],
    risk: Annotated[Risk, typer.Option("--risk", help="Risk level.")],
    description: Annotated[str | None, typer.Option("--description", help="Description.")] = None,
) -> None:
    """Create an environment."""
    body: dict[str, Any] = {"name": name, "risk_level": risk.value}
    if description is not None:
        body["description"] = description
    env = get_client().post("/environments", json=body)
    emit(
        env,
        lambda e: (
            out.print(f"[green]✓[/green] Environment [bold]{escape(name)}[/bold] created."),
            environment_detail(e),
        ),
    )


@app.command("update")
def update(
    ref: EnvRef,
    name: Annotated[str | None, typer.Option("--name", help="New name.")] = None,
    risk: Annotated[Risk | None, typer.Option("--risk", help="New risk level.")] = None,
    description: Annotated[
        str | None, typer.Option("--description", help="New description.")
    ] = None,
) -> None:
    """Rename an environment or change its risk level or description."""
    body: dict[str, Any] = {}
    if name is not None:
        body["name"] = name
    if risk is not None:
        body["risk_level"] = risk.value
    if description is not None:
        body["description"] = description
    if not body:
        raise CliError("Nothing to update.", hint="Pass --name, --risk or --description.")
    client = get_client()
    env = resolve.environment(client, ref)
    updated = client.patch(f"/environments/{env['id']}", body)
    emit(
        updated,
        lambda e: (
            out.print(
                f"[green]✓[/green] Environment [bold]{escape(str(e.get('name')))}[/bold] updated."
            ),
            environment_detail(e),
        ),
    )


@app.command("remove")
def remove(
    ref: EnvRef,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
) -> None:
    """Delete an environment (refused while accounts or rules use it)."""
    client = get_client()
    env = resolve.environment(client, ref)
    if not yes:
        typer.confirm(f"Delete environment {env['name']}?", abort=True, err=True)
    client.delete(f"/environments/{env['id']}")
    emit_ok(f"Environment {env['name']} deleted.")
