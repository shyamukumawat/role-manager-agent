"""``rolemgr usage``: LLM token use and the daily budget."""

from __future__ import annotations

from typing import Annotated, Any

import typer
from rich.markup import escape

from rolemgr_cli import resolve
from rolemgr_cli.render import emit, new_table, out, relative_time
from rolemgr_cli.render.fmt import parse_ts
from rolemgr_cli.state import get_client


def _n(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def render_usage(data: dict[str, Any]) -> None:
    budget = data.get("budget") or {}
    limit, used = _n(budget.get("daily_tokens")), _n(budget.get("used_today"))
    if limit <= 0:
        out.print(f"[bold]Today:[/bold] {used:,} tokens [dim](no daily budget)[/dim]")
    else:
        pct = used / limit * 100
        style = "red" if pct >= 100 else "yellow" if pct >= 80 else "green"
        out.print(
            f"[bold]Today:[/bold] [{style}]{used:,}[/{style}] of {limit:,} tokens "
            f"[{style}]({pct:.1f}%)[/{style}]"
        )
    resets = budget.get("resets_at")
    if resets:
        ts = parse_ts(str(resets))
        when = ts.strftime("%Y-%m-%d %H:%M UTC") if ts else escape(str(resets))
        out.print(f"[dim]Resets {relative_time(str(resets))} ({when}).[/dim]")

    days = data.get("days") or []
    if not days:
        out.print("[dim]No usage in this period.[/dim]")
        return
    table = new_table("Date", "Input", "Output", "Total", "Cache read", "LLM calls")
    totals = [0, 0, 0, 0]
    for d in days:
        tin, tout = _n(d.get("input_tokens")), _n(d.get("output_tokens"))
        cache, calls = _n(d.get("cache_read_tokens")), _n(d.get("llm_calls"))
        for i, v in enumerate((tin, tout, cache, calls)):
            totals[i] += v
        table.add_row(
            escape(str(d.get("date"))),
            f"{tin:,}",
            f"{tout:,}",
            f"[bold]{tin + tout:,}[/bold]",
            f"[dim]{cache:,}[/dim]",
            f"{calls:,}",
        )
    if len(days) > 1:
        table.add_section()
        table.add_row(
            "[bold]Total[/bold]",
            f"{totals[0]:,}",
            f"{totals[1]:,}",
            f"[bold]{totals[0] + totals[1]:,}[/bold]",
            f"[dim]{totals[2]:,}[/dim]",
            f"{totals[3]:,}",
        )
    out.print(table)
    out.print("[dim]The budget counts input + output tokens; cache reads are free.[/dim]")


def usage(
    days: Annotated[
        int, typer.Option("--days", "-d", min=1, max=90, help="Number of days (1-90).")
    ] = 7,
    person: Annotated[
        str | None,
        typer.Option("--person", help="Someone else's usage (email or ID; super_admin)."),
    ] = None,
) -> None:
    """Show today's token budget and usage per day."""
    client = get_client()
    params: dict[str, Any] = {"days": days}
    if person:
        params["person_id"] = resolve.person(client, person)["id"]
    emit(client.get("/usage", **params), render_usage)


def register(app: typer.Typer) -> None:
    app.command("usage")(usage)
