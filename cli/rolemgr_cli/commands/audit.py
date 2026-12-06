"""``rolemgr audit``: the audit log."""

from __future__ import annotations

from typing import Annotated

import typer

from rolemgr_cli.render import is_json, out, print_json
from rolemgr_cli.render.tables import audit_table
from rolemgr_cli.state import get_client

app = typer.Typer(help="Read the audit log.", no_args_is_help=True)


@app.command("tail")
def tail(
    action: Annotated[
        str | None, typer.Option("--action", help="Only this action, e.g. auth.login_failed.")
    ] = None,
    actor: Annotated[
        str | None, typer.Option("--actor-id", help="Only this actor (person ID).")
    ] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, max=200, help="Events.")] = 20,
) -> None:
    """Show the most recent audit events (newest last)."""
    page = get_client().get("/audit", action=action, actor_id=actor, limit=limit)
    if is_json():
        print_json(page)
        return
    items = page.get("items", [])
    if not items:
        out.print("[dim]No audit events.[/dim]")
        return
    # The API returns newest first; a tail reads top to bottom, newest last.
    audit_table(list(reversed(items)))
