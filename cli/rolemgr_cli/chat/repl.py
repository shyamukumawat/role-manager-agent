"""The interactive chat loop and one-shot mode."""

from __future__ import annotations

from typing import Any

from rich.console import Console
from rich.markup import escape

from rolemgr_cli.chat.api import ChatSession, list_sessions
from rolemgr_cli.chat.credentials import run_credentials_flow
from rolemgr_cli.chat.render import (
    USER_PROMPT,
    TurnOutcome,
    TurnRenderer,
    print_header,
    print_history,
    sessions_table,
)
from rolemgr_cli.client import ApiClient
from rolemgr_cli.errors import ApiError, CliError, NotLoggedIn
from rolemgr_cli.render.errors import render_exception

HISTORY_LIMIT = 20
# How far back (in events) a resume reads to find a running or waiting turn.
CATCH_UP_WINDOW = 500
NO_CREDENTIALS_STATUSES = {"cancelled", "failed", "refused", "max_steps"}
HELP = """[bold]Commands[/bold]
  /new        start a new chat
  /sessions   list your chats
  /help       show this help
  /exit       leave (or Ctrl-D)
[dim]Ctrl-C while the assistant answers cancels the reply; at the prompt it exits.[/dim]"""


class ChatRepl:
    def __init__(self, client: ApiClient, console: Console, *, show_usage: bool = True) -> None:
        self.client = client
        self.console = console
        self.show_usage = show_usage
        self.chat: ChatSession | None = None

    # ------------------------------------------------------------ sessions

    def start_new(self, *, header: bool = True) -> None:
        self.chat = ChatSession.create(self.client)
        if header:
            print_header(self.console, self.chat.info)

    def resume(self, session_id: str, *, header: bool = True, history: bool = True) -> None:
        chat = ChatSession.load(self.client, session_id)
        self.chat = chat
        active = chat.info.get("active_turn") or None
        active_id = str(active["id"]) if active else None
        if header:
            print_header(self.console, chat.info)
        if history:
            # A turn still running is replayed live below, so leave its messages out here.
            live_turn = active_id if active and active.get("status") != "awaiting_input" else None
            msgs = [m for m in chat.messages() if not live_turn or m.get("turn_id") != live_turn]
            shown = msgs[-HISTORY_LIMIT:]
            print_history(self.console, shown, omitted=len(msgs) - len(shown))
        self._catch_up(active)

    def _catch_up(self, active: dict[str, Any] | None) -> None:
        """Position the stream at the session's newest event before the next message.

        With no active turn, streaming simply starts at ``last_event_seq`` (no replay). A turn
        that is still running, or waiting for credentials, is found by reading back at most
        :data:`CATCH_UP_WINDOW` events. Servers without ``last_event_seq`` are read from 0.
        """
        assert self.chat is not None
        newest = self.chat.info.get("last_event_seq")
        if not active:
            if isinstance(newest, int):
                self.chat.last_seq = newest
                return
            for _ev in self.chat.events():  # older server: replay silently to learn the seq
                pass
            return
        if isinstance(newest, int):
            self.chat.last_seq = max(0, newest - CATCH_UP_WINDOW)
        if active.get("status") in ("queued", "running"):
            self._follow_chain(str(active["id"]))
            return
        pending: dict[str, Any] | None = None
        with self.console.status("[dim]Loading chat…[/dim]", spinner="dots"):
            for ev in self.chat.events():
                if ev.turn_id == str(active["id"]) and ev.type == "credentials_request":
                    pending = ev.data
        if pending is not None:
            self.console.print("[dim]This chat is waiting for AWS credentials.[/dim]")
            self._follow_chain(self._send_credentials(pending))

    # ------------------------------------------------------------ turns

    def follow_turn(self, turn_id: str) -> TurnOutcome:
        """Render one turn's events. Ctrl-C cancels it (a second Ctrl-C stops waiting)."""
        assert self.chat is not None
        renderer = TurnRenderer(self.console, turn_id, show_usage=self.show_usage)
        renderer.spin()
        cancelled = False
        resume = False
        try:
            while True:
                try:
                    for ev in self.chat.events(until_turn=turn_id, resume=resume):
                        if ev.turn_id == turn_id:
                            renderer.handle(ev)
                    break
                except KeyboardInterrupt:
                    if cancelled:
                        renderer.note("[dim]Stopped waiting for the cancellation.[/dim]")
                        renderer.outcome.status = renderer.outcome.status or "cancelled"
                        break
                    cancelled = True
                    renderer.note("[yellow]Cancelling…[/yellow]")
                    if not self.chat.cancel():
                        renderer.note("[dim]Nothing to cancel.[/dim]")
                    resume = True
        finally:
            renderer.close()
        return renderer.outcome

    def _follow_chain(self, turn_id: str) -> TurnOutcome:
        """Follow a turn, running the credentials flow (and the next turn) when asked."""
        while True:
            outcome = self.follow_turn(turn_id)
            req = outcome.credentials_request
            if req is None or outcome.status in NO_CREDENTIALS_STATUSES:
                return outcome
            turn_id = self._send_credentials(req)

    def _send_credentials(self, request: dict[str, Any]) -> str:
        assert self.chat is not None
        event = run_credentials_flow(self.client, request, self.console)
        return str(self.chat.post_event(event)["turn_id"])

    def send(self, text: str) -> TurnOutcome:
        assert self.chat is not None
        resp = self.chat.post_message(text)
        return self._follow_chain(str(resp["turn_id"]))

    # ------------------------------------------------------------ REPL

    def slash(self, line: str) -> bool:
        """Run a slash command. Returns False to leave the REPL."""
        cmd = line.split()[0].lower()
        if cmd in ("/exit", "/quit", "/q"):
            return False
        if cmd == "/new":
            self.start_new()
        elif cmd == "/sessions":
            page = list_sessions(self.client)
            sessions_table(
                self.console, page.get("items") or [], self.chat.id if self.chat else None
            )
        elif cmd in ("/help", "/?"):
            self.console.print(HELP)
        else:
            self.console.print(
                f"[yellow]Unknown command {escape(cmd)}.[/yellow] [dim]Type /help.[/dim]"
            )
        return True

    def loop(self) -> None:
        while True:
            try:
                line = self.console.input(USER_PROMPT)
            except (EOFError, KeyboardInterrupt):
                self.console.print()
                return
            line = line.strip()
            if not line:
                continue
            try:
                if line.startswith("/"):
                    if not self.slash(line):
                        return
                    continue
                self.send(line)
            except NotLoggedIn:
                raise
            except (ApiError, CliError) as exc:
                render_exception(exc)
            except KeyboardInterrupt:
                self.console.print("[dim]Interrupted.[/dim]")
