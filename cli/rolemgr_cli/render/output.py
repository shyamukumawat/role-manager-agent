"""Output primitives that respect ``--json``."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any

import typer
from rich import box
from rich.table import Table

from rolemgr_cli.render.console import out
from rolemgr_cli.state import state


def is_json() -> bool:
    return state.json_output


def print_json(data: Any) -> None:
    # Plain echo (not rich) so the output is byte-exact JSON for scripts.
    typer.echo(json.dumps(data, indent=2, sort_keys=False, default=str))


def new_table(*columns: str, title: str | None = None) -> Table:
    table = Table(box=box.SIMPLE_HEAD, title=title, title_justify="left", pad_edge=False)
    for col in columns:
        table.add_column(col, overflow="fold")
    return table


def kv_table(rows: Iterable[tuple[str, Any]], title: str | None = None) -> Table:
    table = Table(box=None, show_header=False, title=title, title_justify="left", pad_edge=False)
    table.add_column(style="bold", no_wrap=True)
    table.add_column(overflow="fold")
    for key, value in rows:
        table.add_row(key, value if isinstance(value, str) else str(value))
    return table


def emit(data: Any, render: Callable[[Any], None]) -> None:
    """Print ``data`` as JSON in ``--json`` mode, otherwise call ``render(data)``."""
    if is_json():
        print_json(data)
    else:
        render(data)


def emit_list(
    items: list[dict[str, Any]],
    next_cursor: str | None,
    render: Callable[[list[dict[str, Any]]], None],
    *,
    empty: str = "Nothing found.",
) -> None:
    if is_json():
        print_json({"items": items, "next_cursor": next_cursor})
        return
    if not items:
        out.print(f"[dim]{empty}[/dim]")
        return
    render(items)
    more_hint(next_cursor)


def more_hint(next_cursor: str | None) -> None:
    if next_cursor:
        out.print("[dim]More results available: add --all to fetch every page.[/dim]")


def success(message: str) -> None:
    out.print(f"[green]✓[/green] {message}")


def emit_ok(message: str, data: Any | None = None) -> None:
    """For actions without a body (204): a check mark, or ``{"ok": true}`` in JSON mode."""
    if is_json():
        print_json(data if data is not None else {"ok": True})
    else:
        success(message)
