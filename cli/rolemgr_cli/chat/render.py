"""Rendering of chat events and history with rich."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rich.console import Console, RenderableType
from rich.live import Live
from rich.markdown import Markdown
from rich.markup import escape
from rich.padding import Padding
from rich.status import Status
from rich.text import Text

from rolemgr_cli.chat.api import ChatEvent
from rolemgr_cli.render.fmt import relative_time

USER_PROMPT = "[bold cyan]you ›[/bold cyan] "

TURN_ERRORS = {
    "llm_unavailable": "The AI provider is unavailable right now. Try again in a moment.",
    "llm_refused": "The model declined this request.",
    "max_steps": (
        "The assistant hit its step limit before finishing. Ask it to continue, "
        "or try a narrower question."
    ),
    "internal_error": "Something went wrong on the server.",
}
FAILED_STATUSES = {"failed", "refused", "max_steps"}


@dataclass
class TurnOutcome:
    turn_id: str
    status: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    text: str = ""
    credentials_request: dict[str, Any] | None = None


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


class TurnRenderer:
    """Renders the events of one turn.

    Consecutive ``thinking_delta`` / ``text_delta`` chunks form a *segment* shown in a rich
    ``Live`` (a dim italic thinking summary, or the answer as Markdown), finalised when another
    kind of event arrives. A spinner fills the gaps while the model or a tool works.
    """

    def __init__(self, console: Console, turn_id: str, *, show_usage: bool = True) -> None:
        self.console = console
        self.outcome = TurnOutcome(turn_id=turn_id)
        self.show_usage = show_usage
        self._status: Status | None = None
        self._live: Live | None = None
        self._kind: str | None = None
        self._buf = ""

    # ------------------------------------------------------------ live helpers

    def spin(self, message: str = "Thinking…") -> None:
        if self._live is not None:
            return
        if self._status is None:
            self._status = self.console.status(f"[dim]{escape(message)}[/dim]", spinner="dots")
            self._status.start()
        else:
            self._status.update(f"[dim]{escape(message)}[/dim]")

    def stop_spin(self) -> None:
        if self._status is not None:
            self._status.stop()
            self._status = None

    def _renderable(self) -> RenderableType:
        if self._kind == "thinking":
            return Padding(Text(self._buf, style="dim italic"), (0, 0, 0, 2))
        return Markdown(self._buf)

    def _segment(self, kind: str, chunk: str) -> None:
        if self._kind != kind:
            self.flush()
            self.stop_spin()
            if kind == "thinking":
                self.console.print("[dim]thinking[/dim]")
            self._kind = kind
            if self.console.is_terminal:
                self._live = Live(
                    self._renderable(), console=self.console, refresh_per_second=10,
                    transient=False,
                )
                self._live.start()
        self._buf += chunk
        if self._live is not None:
            self._live.update(self._renderable())

    def flush(self) -> None:
        """Finish the current thinking/answer segment (prints its final form)."""
        if self._live is not None:
            self._live.update(self._renderable())
            self._live.stop()
        elif self._kind is not None and self._buf:
            # Not a terminal (pipe/log): no live redraw, print the finished segment once.
            self.console.print(self._renderable())
        self._live, self._kind, self._buf = None, None, ""

    def close(self) -> None:
        self.flush()
        self.stop_spin()

    def note(self, markup: str) -> None:
        self.flush()
        self.stop_spin()
        self.console.print(markup)

    # ------------------------------------------------------------ events

    def handle(self, ev: ChatEvent) -> None:
        d = ev.data
        if ev.type == "turn_started":
            self.flush()
            self.spin()
        elif ev.type == "thinking_delta":
            self._segment("thinking", str(d.get("text") or ""))
        elif ev.type == "text_delta":
            text = str(d.get("text") or "")
            self.outcome.text += text
            self._segment("text", text)
        elif ev.type == "tool_started":
            label = d.get("label") or d.get("name") or "Working"
            self.note(f"🔎 {escape(str(label))}…")
            self.spin("Working…")
        elif ev.type == "tool_finished":
            summary = escape(str(d.get("summary") or d.get("name") or ""))
            if d.get("ok"):
                self.note(f"[green]✓ {summary}[/green]")
            else:
                self.note(f"[red]✗ {summary}[/red]")
            self.spin()
        elif ev.type == "notice":
            prefix = "⚠ " if d.get("level") == "warning" else ""
            self.note(f"[dim]{prefix}{escape(str(d.get('message') or ''))}[/dim]")
        elif ev.type == "credentials_request":
            self.flush()
            self.stop_spin()
            self.outcome.credentials_request = d
        elif ev.type == "turn_finished":
            self._finish(d)
        # Unknown event types are ignored (forward compatible).

    def _finish(self, d: dict[str, Any]) -> None:
        self.close()
        o = self.outcome
        o.status = d.get("status")
        o.error_code = d.get("error_code")
        o.error_message = d.get("error_message")
        o.usage = d.get("usage") or {}
        if o.status in FAILED_STATUSES:
            code = o.error_code or o.status or "failed"
            friendly = TURN_ERRORS.get(code) or TURN_ERRORS.get(str(o.status), "")
            line = friendly or "The assistant could not finish."
            self.console.print(f"[bold red]✗[/bold red] [red]{escape(line)}[/red]")
            detail = f"{escape(o.error_message)} " if o.error_message else ""
            self.console.print(f"  [dim]{detail}({escape(code)})[/dim]")
        elif o.status == "cancelled":
            self.console.print("[yellow]Cancelled.[/yellow]")
        if self.show_usage and o.usage:
            tin, tout = _int(o.usage.get("input_tokens")), _int(o.usage.get("output_tokens"))
            if tin or tout:
                self.console.print(f"[dim]{tin:,} in · {tout:,} out tokens[/dim]")


# ------------------------------------------------------------------ header & history


def print_header(console: Console, info: dict[str, Any]) -> None:
    title = escape(str(info.get("title") or "New chat"))
    model = escape("/".join(str(x) for x in (info.get("provider"), info.get("model")) if x))
    console.rule(f"[bold]{title}[/bold]" + (f" [dim]· {model}[/dim]" if model else ""))
    console.print(
        f"[dim]session {escape(str(info.get('id')))} · /new · /sessions · /exit · "
        "Ctrl-C cancels a reply[/dim]"
    )


def print_history(console: Console, messages: list[dict[str, Any]], *, omitted: int = 0) -> None:
    if omitted:
        console.print(f"[dim]… {omitted} earlier message{'s' if omitted != 1 else ''}[/dim]")
    for m in messages:
        role = m.get("role")
        for block in m.get("content") or []:
            if not isinstance(block, dict) or block.get("hidden"):
                continue
            kind = block.get("type")
            if role == "user" and kind == "text":
                console.print(USER_PROMPT + escape(str(block.get("text") or "")))
            elif role == "assistant" and kind == "text":
                console.print(Markdown(str(block.get("text") or "")))
            elif role == "assistant" and kind == "tool_use":
                console.print(f"[dim]🔎 {escape(str(block.get('name') or 'tool'))}[/dim]")
            elif role == "event" and kind == "event":
                console.print(f"[dim]• {escape(_event_line(block))}[/dim]")
    if messages:
        console.rule(style="dim")


def _event_line(block: dict[str, Any]) -> str:
    if block.get("kind") == "connection_result":
        name = block.get("connection_name") or "connection"
        if block.get("ok"):
            return f"connection {name} registered"
        return f"connection {name} not registered ({block.get('error_code') or 'failed'})"
    return str(block.get("kind") or "event")


def sessions_table(console: Console, items: list[dict[str, Any]], current: str | None) -> None:
    from rolemgr_cli.render.output import new_table

    if not items:
        console.print("[dim]No chats yet.[/dim]")
        return
    table = new_table("", "Title", "Turns", "Last message", "ID")
    for s in items:
        active = s.get("active_turn")
        title = escape(str(s.get("title") or ""))
        if active:
            title += f" [yellow]({escape(str(active.get('status')))})[/yellow]"
        table.add_row(
            "[bold]›[/bold]" if s.get("id") == current else "",
            title,
            str(s.get("turn_count", 0)),
            relative_time(s.get("last_message_at")),
            f"[dim]{escape(str(s.get('id')))}[/dim]",
        )
    console.print(table)
    console.print("[dim]Resume one with `rolemgr chat --session ID`.[/dim]")
