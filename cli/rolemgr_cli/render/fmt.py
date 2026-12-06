"""Small formatting helpers returning rich markup strings."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from rich.markup import escape

RISK_STYLES = {
    "low": "green",
    "medium": "yellow",
    "high": "dark_orange",
    "critical": "bold red",
}

STATUS_STYLES = {
    "active": "green",
    "done": "green",
    "pending": "yellow",
    "queued": "yellow",
    "running": "cyan",
    "error": "red",
    "failed": "red",
    "locked": "red",
    "disabled": "dim",
    "offboarded": "dim",
    "suspended": "yellow",
    "closed": "dim",
    "unreachable": "red",
}

ROLE_STYLES = {"super_admin": "bold magenta", "admin": "cyan", "viewer": ""}


def dash(value: Any) -> str:
    if value is None or value == "" or value == [] or value == {}:
        return "[dim]-[/dim]"
    return escape(str(value))


def _styled(value: str | None, styles: dict[str, str]) -> str:
    if not value:
        return "[dim]-[/dim]"
    style = styles.get(value, "")
    text = escape(value)
    return f"[{style}]{text}[/{style}]" if style else text


def risk(value: str | None) -> str:
    return _styled(value, RISK_STYLES)


def status(value: str | None) -> str:
    return _styled(value, STATUS_STYLES)


def role(value: str | None) -> str:
    return _styled(value, ROLE_STYLES)


def login_label(person: dict[str, Any]) -> str:
    if not person.get("has_login"):
        return "[dim]no login[/dim]"
    label = status(person.get("login_status"))
    if person.get("must_change_password"):
        label += " [yellow](must change pw)[/yellow]"
    return label


def yes_star(value: bool | None) -> str:
    return "[yellow]★[/yellow]" if value else ""


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def relative_time(value: str | None, *, never: str = "never", now: datetime | None = None) -> str:
    """``"12 min ago"``, ``"in 3 h"``, ``"just now"``; ``never`` for null."""
    ts = parse_ts(value)
    if ts is None:
        return f"[dim]{never}[/dim]" if value is None else escape(str(value))
    now = now or datetime.now(UTC)
    seconds = int((now - ts).total_seconds())
    future = seconds < 0
    seconds = abs(seconds)
    if seconds < 45:
        return "just now"
    if seconds < 3600:
        text = f"{max(1, round(seconds / 60))} min"
    elif seconds < 86400:
        text = f"{round(seconds / 3600)} h"
    elif seconds < 86400 * 30:
        days = round(seconds / 86400)
        text = f"{days} day{'s' if days != 1 else ''}"
    elif seconds < 86400 * 365:
        months = round(seconds / (86400 * 30))
        text = f"{months} month{'s' if months != 1 else ''}"
    else:
        years = round(seconds / (86400 * 365))
        text = f"{years} year{'s' if years != 1 else ''}"
    return f"in {text}" if future else f"{text} ago"
