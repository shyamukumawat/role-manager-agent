"""``rolemgr chat``: talk to the rolemgr assistant."""

from __future__ import annotations

import contextlib
from typing import Annotated

import typer

from rolemgr_cli.chat.repl import ChatRepl
from rolemgr_cli.errors import CliError
from rolemgr_cli.render import out
from rolemgr_cli.state import get_client

OK_STATUSES = {"done", "awaiting_input"}


def chat(
    session: Annotated[
        str | None, typer.Option("--session", "-s", help="Resume this chat session (ID).")
    ] = None,
    new: Annotated[bool, typer.Option("--new", help="Start a new chat (the default).")] = False,
    message: Annotated[
        str | None,
        typer.Option("--message", "-m", help="Ask one question, print the answer and exit."),
    ] = None,
) -> None:
    """Chat with the rolemgr assistant.

    Interactive by default. Ctrl-C cancels the reply in progress; at the prompt, Ctrl-C or
    Ctrl-D exits. Use -m for scripts: the exit code is 1 if the answer did not complete.
    """
    if session and new:
        raise CliError("Use either --session or --new, not both.")
    if message is not None and not message.strip():
        raise CliError("The message is empty.")

    client = get_client()
    repl = ChatRepl(client, out)
    interactive = message is None
    if session:
        repl.resume(session, header=interactive, history=interactive)
    else:
        repl.start_new(header=interactive)

    if message is not None:
        outcome = repl.send(message)
        if outcome.status not in OK_STATUSES:
            raise typer.Exit(1)
        return

    with contextlib.suppress(ImportError):
        import readline  # noqa: F401  (line editing and history for input())
    repl.loop()


def register(app: typer.Typer) -> None:
    app.command("chat")(chat)
