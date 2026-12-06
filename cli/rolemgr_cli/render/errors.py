"""Error display: ``message`` in red, the ``code`` dimmed, then useful details."""

from __future__ import annotations

from rich.markup import escape

from rolemgr_cli.errors import ApiError, CliError, NotLoggedIn
from rolemgr_cli.render.console import err

CODE_HINTS = {
    "password_change_required": "Run `rolemgr change-password` first.",
    "invalid_token": "Run `rolemgr login` to sign in again.",
    "rate_limited": "Wait a minute and try again.",
}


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
