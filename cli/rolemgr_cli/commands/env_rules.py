"""``rolemgr env-rules``: rules that classify accounts into environments."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated, Any

import typer

from rolemgr_cli.errors import CliError
from rolemgr_cli.render import emit_list, is_json, out, print_json
from rolemgr_cli.render.tables import rules_table
from rolemgr_cli.state import get_client

app = typer.Typer(help="Rules that classify accounts into environments.", no_args_is_help=True)


def _load_rules(file: str) -> list[dict[str, Any]]:
    try:
        text = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")
    except OSError as exc:
        raise CliError(f"Can't read {file}: {exc.strerror or exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CliError(f"{file} is not valid JSON: {exc}") from exc
    # Accept either the bare array or the full PUT body {"rules": [...]}.
    if isinstance(data, dict) and "rules" in data:
        data = data["rules"]
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        raise CliError(
            f"{file} must contain a JSON array of rules.",
            hint='Example: [{"match_type": "name_regex", "match_key": null, '
            '"match_value": ".*-prod$", "environment": "prod"}]',
        )
    return data


@app.command("show")
def show_rules() -> None:
    """Show the rules, in priority order (first match wins)."""
    page = get_client().get("/environment-rules")
    emit_list(
        page.get("items", []),
        page.get("next_cursor"),
        rules_table,
        empty="No rules: every account without a manual environment is unclassified.",
    )


@app.command("set")
def set_rules(
    file: Annotated[
        str, typer.Option("--file", "-f", help="JSON file with the rule array ('-' for stdin).")
    ],
) -> None:
    """Replace ALL rules with the ones in a file, then reclassify accounts."""
    rules = _load_rules(file)
    data = get_client().put("/environment-rules", {"rules": rules})
    if is_json():
        print_json(data)
        return
    out.print(f"[green]✓[/green] Saved {len(data.get('items', []))} rule(s).")
    if data.get("items"):
        rules_table(data["items"])
    out.print(f"Reclassified [bold]{data.get('reclassified', 0)}[/bold] account(s).")
