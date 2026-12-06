"""Server-side admin commands:  rolemgr-server <command>

    rolemgr-server init-db                       # dev only: create tables without Alembic
    rolemgr-server create-superadmin --email a@b.com --name "A B" [--password-stdin]
"""

import sys

import typer
from email_validator import EmailNotValidError, validate_email
from rich.console import Console
from sqlalchemy import func, select

app = typer.Typer(help="rolemgr server administration", no_args_is_help=True)
console = Console()
err = Console(stderr=True)


@app.callback()
def _main() -> None:
    """rolemgr server administration."""


@app.command("init-db")
def init_db() -> None:
    """DEV ONLY: create all tables with SQLAlchemy create_all."""
    from src.db.base import Base
    from src.db.registry import import_all_models
    from src.db.session import get_engine

    err.print(
        "[yellow]Warning:[/yellow] init-db is for local development only. "
        "Use Alembic migrations (alembic upgrade head) in production."
    )
    import_all_models()
    Base.metadata.create_all(get_engine())
    console.print("Tables created.")


def _read_password(password_stdin: bool) -> str:
    if password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    return typer.prompt("Password", hide_input=True, confirmation_prompt=True)


@app.command("create-superadmin")
def create_superadmin(
    email: str = typer.Option(..., "--email", help="Email of the first super admin"),
    name: str = typer.Option(..., "--name", help="Display name"),
    password_stdin: bool = typer.Option(
        False, "--password-stdin", help="Read the password from stdin instead of prompting"
    ),
) -> None:
    """Bootstrap the first super admin. Refuses if any person already exists."""
    from src.audit.service import record
    from src.auth.service import create_login, validate_new_password
    from src.common.errors import ValidationFailed
    from src.db.registry import import_all_models
    from src.db.session import session_scope
    from src.people.models import Person

    import_all_models()
    try:
        email = validate_email(email.strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError as exc:
        err.print(f"[red]Invalid email:[/red] {exc}")
        raise typer.Exit(2) from exc
    name = name.strip()
    if not name:
        err.print("[red]--name must not be empty[/red]")
        raise typer.Exit(2)

    with session_scope() as db:
        if db.scalar(select(func.count()).select_from(Person)):
            err.print(
                "[red]Refusing:[/red] people already exist. create-superadmin only bootstraps "
                "an empty database; use the API to add more people."
            )
            raise typer.Exit(1)

    password = _read_password(password_stdin)
    try:
        validate_new_password(password)
    except ValidationFailed as exc:
        err.print(f"[red]{exc.message}[/red]")
        raise typer.Exit(2) from exc

    with session_scope() as db:
        # Re-check inside the writing transaction.
        if db.scalar(select(func.count()).select_from(Person)):
            err.print("[red]Refusing:[/red] people already exist.")
            raise typer.Exit(1)
        person = Person(
            email=email, display_name=name, kind="human", role="super_admin", status="active"
        )
        db.add(person)
        db.flush()
        create_login(db, person, password, must_change_password=False)
        record(
            db,
            action="bootstrap.superadmin_created",
            actor_type="system",
            target_type="person",
            target_id=str(person.id),
            details={"email": email},
        )
        person_id = person.id

    console.print(f"Super admin [bold]{email}[/bold] created (id {person_id}).")


if __name__ == "__main__":
    app()
