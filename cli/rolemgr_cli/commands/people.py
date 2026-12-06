"""``rolemgr people``: rolemgr users."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any

import typer
from rich.markup import escape
from rich.panel import Panel

from rolemgr_cli import resolve
from rolemgr_cli.render import emit, emit_list, emit_ok, is_json, out, print_json
from rolemgr_cli.render.tables import people_table, person_detail
from rolemgr_cli.state import get_client

app = typer.Typer(help="Manage rolemgr users.", no_args_is_help=True)

PersonRef = Annotated[str, typer.Argument(metavar="ID|EMAIL", help="Person ID or email.")]


class Role(StrEnum):
    viewer = "viewer"
    admin = "admin"
    super_admin = "super_admin"


class PersonStatus(StrEnum):
    active = "active"
    offboarded = "offboarded"


def _show_temporary_password(email: str, password: str) -> None:
    out.print(
        Panel(
            f"[bold]{escape(password)}[/bold]",
            title=f"Temporary password for {escape(email)}",
            title_align="left",
            border_style="yellow",
            expand=False,
        )
    )
    out.print(
        "[yellow]⚠ This password is shown only once and is not stored anywhere.[/yellow]\n"
        "[yellow]  Share it securely (e.g. a password manager or in person), not in plain "
        "email or chat. They must change it at first login.[/yellow]"
    )


@app.command("list")
def list_people(
    role: Annotated[Role | None, typer.Option("--role", help="Filter by role.")] = None,
    status: Annotated[
        PersonStatus | None, typer.Option("--status", help="Filter by status.")
    ] = None,
    q: Annotated[str | None, typer.Option("--q", help="Search email or name.")] = None,
    limit: Annotated[int, typer.Option("--limit", min=1, max=200, help="Page size.")] = 50,
    all_pages: Annotated[bool, typer.Option("--all", help="Fetch every page.")] = False,
) -> None:
    """List people."""
    client = get_client()
    params: dict[str, Any] = {
        "role": role.value if role else None,
        "status": status.value if status else None,
        "q": q,
    }
    if all_pages:
        items, cursor = client.list_all("/people", params), None
    else:
        page = client.get("/people", **params, limit=limit)
        items, cursor = page.get("items", []), page.get("next_cursor")
    emit_list(items, cursor, people_table, empty="No people found.")


@app.command("show")
def show(ref: PersonRef) -> None:
    """Show one person."""
    client = get_client()
    emit(resolve.person(client, ref), person_detail)


@app.command("add")
def add(
    email: Annotated[str, typer.Argument(help="Email address.")],
    name: Annotated[str, typer.Option("--name", help="Display name.")],
    role: Annotated[Role, typer.Option("--role", help="Role to assign.")],
    no_login: Annotated[
        bool, typer.Option("--no-login", help="Create the person without a login.")
    ] = False,
) -> None:
    """Add a person. Prints their temporary password once."""
    client = get_client()
    data = client.post(
        "/people",
        json={
            "email": email,
            "display_name": name,
            "role": role.value,
            "create_login": not no_login,
        },
    )
    if is_json():
        print_json(data)
        return
    person = data.get("person") or {}
    out.print(f"[green]✓[/green] Added [bold]{escape(str(person.get('email', email)))}[/bold].")
    person_detail(person)
    if data.get("temporary_password"):
        _show_temporary_password(person.get("email", email), data["temporary_password"])


@app.command("set-role")
def set_role(ref: PersonRef, role: Annotated[Role, typer.Argument(help="New role.")]) -> None:
    """Change a person's role."""
    client = get_client()
    person = client.patch(f"/people/{resolve.person_id(client, ref)}", {"role": role.value})
    emit(
        person,
        lambda p: out.print(
            f"[green]✓[/green] {escape(p.get('email', ref))} is now [bold]{p.get('role')}[/bold]."
        ),
    )


def _set_login_status(ref: str, login_status: str, verb: str) -> None:
    client = get_client()
    person = client.patch(
        f"/people/{resolve.person_id(client, ref)}", {"login_status": login_status}
    )
    emit(
        person,
        lambda p: out.print(f"[green]✓[/green] Login {verb} for {escape(p.get('email', ref))}."),
    )


@app.command("disable")
def disable(ref: PersonRef) -> None:
    """Disable a person's login (signs out all their sessions)."""
    _set_login_status(ref, "disabled", "disabled")


@app.command("enable")
def enable(ref: PersonRef) -> None:
    """Enable a person's login (also clears a lockout)."""
    _set_login_status(ref, "active", "enabled")


@app.command("reset-password")
def reset_password(ref: PersonRef) -> None:
    """Reset a password. Prints the new temporary password once."""
    client = get_client()
    person = resolve.person(client, ref)
    data = client.post(f"/people/{person['id']}/reset-password")
    if is_json():
        print_json(data)
        return
    out.print(
        f"[green]✓[/green] Password reset for {escape(person.get('email', ref))}; "
        "all their sessions were signed out."
    )
    _show_temporary_password(person.get("email", ref), data["temporary_password"])


@app.command("revoke-sessions")
def revoke_sessions(ref: PersonRef) -> None:
    """Sign a person out of every session."""
    client = get_client()
    client.post(f"/people/{resolve.person_id(client, ref)}/revoke-sessions")
    emit_ok(f"All sessions of {ref} were revoked.")
