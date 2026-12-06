"""Entry point: ``rolemgr = rolemgr_cli.main:app``."""

from __future__ import annotations

from typing import Annotated, Any

import click
import typer
from typer.core import TyperGroup

from rolemgr_cli import __version__
from rolemgr_cli.commands import (
    accounts,
    audit,
    auth,
    chat,
    connections,
    env_rules,
    environments,
    jobs,
    setup,
    usage,
)
from rolemgr_cli.commands import people as people_cmd
from rolemgr_cli.errors import ApiError, CliError
from rolemgr_cli.render import render_exception
from rolemgr_cli.state import configure

GLOBAL_FLAGS = ("--json",)


class RolemgrGroup(TyperGroup):
    """Root group: renders our errors consistently and lets ``--json`` go anywhere."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        # `rolemgr people list --json` == `rolemgr --json people list`.
        if "--" in args:
            cut = args.index("--")
            head, tail = args[:cut], args[cut:]
        else:
            head, tail = args, []
        flags = [a for a in head if a in GLOBAL_FLAGS]
        rest = [a for a in head if a not in GLOBAL_FLAGS]
        return super().parse_args(ctx, flags + rest + tail)

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except (ApiError, CliError) as exc:
            raise typer.Exit(render_exception(exc)) from exc


app = typer.Typer(
    cls=RolemgrGroup,
    name="rolemgr",
    help="rolemgr: governed access management, from your terminal.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)


def _version(value: bool) -> None:
    if value:
        typer.echo(f"rolemgr {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    server: Annotated[
        str | None,
        typer.Option(
            "--server",
            envvar="ROLEMGR_SERVER",
            help="Server URL (overrides the configured one).",
        ),
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print raw JSON (for scripting).")
    ] = False,
    version: Annotated[
        bool,
        typer.Option("--version", callback=_version, is_eager=True, help="Show the version."),
    ] = False,
) -> None:
    configure(server, json_output)


auth.register(app)
app.add_typer(people_cmd.app, name="people")
app.add_typer(connections.app, name="connections")
app.add_typer(accounts.app, name="accounts")
app.add_typer(environments.app, name="environments")
app.add_typer(env_rules.app, name="env-rules")
app.add_typer(jobs.app, name="jobs")
app.add_typer(audit.app, name="audit")
chat.register(app)
app.add_typer(setup.app, name="setup")
usage.register(app)


if __name__ == "__main__":
    app()
