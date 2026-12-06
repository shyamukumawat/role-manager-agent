"""``rolemgr jobs``: background job status."""

from __future__ import annotations

import time
from typing import Annotated, Any

import typer
from rich.markup import escape

from rolemgr_cli.client import ApiClient
from rolemgr_cli.errors import CliError
from rolemgr_cli.render import emit, err, is_json, out, print_json
from rolemgr_cli.render.tables import job_detail
from rolemgr_cli.state import get_client

app = typer.Typer(help="Inspect and wait for background jobs.", no_args_is_help=True)

TERMINAL = {"done", "failed"}
DEFAULT_TIMEOUT = 600.0
POLL_INTERVAL = 2.0


def wait_for_job(
    client: ApiClient,
    job_id: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    interval: float | None = None,
) -> dict[str, Any]:
    """Poll ``GET /jobs/{id}`` until done/failed. Raises CliError on timeout."""
    interval = POLL_INTERVAL if interval is None else interval
    deadline = time.monotonic() + timeout
    with err.status(f"Waiting for job {job_id}...", spinner="dots") as spinner:
        while True:
            job = client.get(f"/jobs/{job_id}")
            if job.get("status") in TERMINAL:
                return job
            spinner.update(f"Job {job.get('type', job_id)} is {job.get('status')}...")
            if time.monotonic() >= deadline:
                raise CliError(
                    f"Timed out after {timeout:g}s waiting for job {job_id} "
                    f"(still {job.get('status')}).",
                    hint=f"Check later with `rolemgr jobs show {job_id}`.",
                )
            time.sleep(interval)


def finish_job(job: dict[str, Any]) -> None:
    """Report a finished job; exit 1 if it failed."""
    if is_json():
        print_json(job)
    elif job.get("status") == "done":
        out.print(f"[green]✓[/green] Job [bold]{escape(str(job.get('type')))}[/bold] finished.")
        job_detail(job)
    else:
        reason = escape(str(job.get("last_error") or "unknown error"))
        err.print(f"[bold red]Job failed:[/bold red] [red]{reason}[/red]")
        job_detail(job)
    if job.get("status") != "done":
        raise typer.Exit(1)


def wait_and_report(client: ApiClient, job_id: str, timeout: float = DEFAULT_TIMEOUT) -> None:
    finish_job(wait_for_job(client, job_id, timeout=timeout))


@app.command("show")
def show(job_id: Annotated[str, typer.Argument(help="Job ID.")]) -> None:
    """Show a job's status and result."""
    client = get_client()
    emit(client.get(f"/jobs/{job_id}"), job_detail)


@app.command("wait")
def wait(
    job_id: Annotated[str, typer.Argument(help="Job ID.")],
    timeout: Annotated[
        float, typer.Option("--timeout", help="Give up after this many seconds.")
    ] = DEFAULT_TIMEOUT,
    interval: Annotated[
        float, typer.Option("--interval", help="Seconds between polls.", hidden=True)
    ] = POLL_INTERVAL,
) -> None:
    """Wait until a job is done or failed (exit 1 if it failed)."""
    client = get_client()
    finish_job(wait_for_job(client, job_id, timeout=timeout, interval=interval))
