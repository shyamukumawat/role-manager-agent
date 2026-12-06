"""Error display: ``message`` in red, the ``code`` dimmed, then useful details."""

from __future__ import annotations

from rich.markup import escape

from rolemgr_cli.errors import ApiError, CliError, NotLoggedIn
from rolemgr_cli.render.console import err
from rolemgr_cli.render.fmt import parse_ts, relative_time

CODE_HINTS = {
    "password_change_required": "Run `rolemgr change-password` first.",
    "invalid_token": "Run `rolemgr login` to sign in again.",
    "rate_limited": "Wait a minute and try again.",
    # chat
    "turn_in_progress": (
        "The assistant is still answering in this chat. Wait for it to finish "
        "(or cancel it with Ctrl-C), then send your message again."
    ),
    "session_full": (
        "This chat has reached its turn limit. Type /new (or run `rolemgr chat --new`) "
        "to start a new chat."
    ),
    "session_archived": (
        "This chat is archived. Type /new (or run `rolemgr chat --new`) to start a new chat."
    ),
    "session_not_found": "Type /sessions to list your chats.",
    "budget_exceeded": "Your daily token budget is used up. Check it with `rolemgr usage`.",
    "llm_not_configured": (
        "The server has no API key for its LLM provider. Ask your rolemgr administrator to "
        "configure one."
    ),
}


def _budget_lines(d: dict) -> list[str]:
    lines: list[str] = []
    if d.get("used") is not None and d.get("limit") is not None:
        try:
            lines.append(f"used {int(d['used']):,} of {int(d['limit']):,} tokens today")
        except (TypeError, ValueError):
            lines.append(f"used {d['used']} of {d['limit']} tokens today")
    if d.get("resets_at"):
        ts = parse_ts(str(d["resets_at"]))
        when = ts.strftime("%Y-%m-%d %H:%M UTC") if ts else str(d["resets_at"])
        lines.append(f"resets {relative_time(str(d['resets_at']))} ({when})")
    return lines


def _details_lines(exc: ApiError) -> list[str]:
    d = exc.details or {}
    lines: list[str] = []
    if exc.code == "validation_error" and isinstance(d.get("errors"), list):
        for e in d["errors"]:
            if not isinstance(e, dict):
                continue
            loc = ".".join(str(p) for p in e.get("loc", []) if p not in ("body", "query"))
            lines.append(f"{loc or 'request'}: {e.get('msg', '')}")
        return lines
    if exc.code == "insufficient_permissions" and d.get("required"):
        return [f"requires capability: {d['required']}"]
    if exc.code == "budget_exceeded":
        return _budget_lines(d)
    for key, value in d.items():
        lines.append(f"{key}: {value}")
    return lines


def render_exception(exc: Exception) -> int:
    """Print ``exc`` to stderr and return the exit code to use."""
    if isinstance(exc, ApiError):
        err.print(
            f"[bold red]Error:[/bold red] [red]{escape(exc.message)}[/red] [dim]({exc.code})[/dim]"
        )
        for line in _details_lines(exc):
            err.print(f"  [dim]{escape(line)}[/dim]")
        if exc.code in CODE_HINTS:
            err.print(f"[dim]{CODE_HINTS[exc.code]}[/dim]")
        return 1
    if isinstance(exc, NotLoggedIn):
        err.print(f"[yellow]{escape(exc.message)}[/yellow]")
        if exc.hint:
            err.print(escape(exc.hint))
        return exc.exit_code
    if isinstance(exc, CliError):
        err.print(f"[bold red]Error:[/bold red] [red]{escape(exc.message)}[/red]")
        if exc.hint:
            err.print(f"[dim]{escape(exc.hint)}[/dim]")
        return exc.exit_code
    raise exc
