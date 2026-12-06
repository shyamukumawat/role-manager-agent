"""``rolemgr setup``: helpers for connecting AWS."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.markup import escape

from rolemgr_cli.errors import CliError
from rolemgr_cli.render import dash, is_json, new_table, out, print_json
from rolemgr_cli.state import get_client

app = typer.Typer(help="Set up AWS for rolemgr.", no_args_is_help=True)

TEMPLATE_NAME_RE = re.compile(r"^[a-z0-9-]+\.yaml$")
BROKER_TEMPLATE = "rolemgr-broker.yaml"


def _size(value: Any) -> str:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return "[dim]-[/dim]"
    return f"{n / 1024:.1f} KB" if n >= 1024 else f"{n} B"


@app.command("templates")
def templates(
    out_dir: Annotated[
        Path, typer.Option("--out", "-o", help="Folder to download the templates into.")
    ] = Path("rolemgr-templates"),
) -> None:
    """List the CloudFormation templates and download them all."""
    client = get_client()
    items: list[dict[str, Any]] = client.get("/setup/templates").get("items") or []
    if not items:
        if is_json():
            print_json({"items": [], "out_dir": str(out_dir), "files": []})
        else:
            out.print("[dim]The server has no setup templates.[/dim]")
        return

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CliError(f"Cannot create {out_dir}: {exc.strerror or exc}") from exc

    files: list[str] = []
    for item in items:
        name = str(item.get("name") or "")
        # Never trust a server-provided name as a path.
        if not TEMPLATE_NAME_RE.fullmatch(name):
            raise CliError(f"The server listed an invalid template name: {name!r}.")
        content = client.download(f"/setup/templates/{name}")
        path = out_dir / name
        path.write_bytes(content)
        files.append(str(path))

    if is_json():
        print_json({"items": items, "out_dir": str(out_dir), "files": files})
        return

    table = new_table("Template", "Size", "Description")
    for item in items:
        table.add_row(
            escape(str(item.get("name"))), _size(item.get("size")), dash(item.get("description"))
        )
    out.print(table)
    out.print(
        f"[green]✓[/green] Downloaded {len(files)} template{'s' if len(files) != 1 else ''} "
        f"to [bold]{escape(str(out_dir))}[/bold]"
    )
    names = [str(i.get("name")) for i in items]
    first = BROKER_TEMPLATE if BROKER_TEMPLATE in names else names[0]
    out.print("\n[bold]Next steps[/bold]")
    out.print(
        f"  1. In the AWS console, open CloudFormation → Create stack, and upload "
        f"[bold]{escape(str(out_dir / first))}[/bold]."
    )
    out.print(
        "  2. Create an access key for the user the stack creates, then run `rolemgr chat` "
        "and ask it to connect your AWS account (or use `rolemgr connections add`)."
    )
