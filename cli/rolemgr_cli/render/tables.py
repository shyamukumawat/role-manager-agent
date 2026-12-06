"""Rich renderers for each API object."""

from __future__ import annotations

import json
from typing import Any

from rich.markup import escape

from rolemgr_cli.render.console import out
from rolemgr_cli.render.fmt import (
    dash,
    login_label,
    relative_time,
    risk,
    role,
    status,
    yes_star,
)
from rolemgr_cli.render.output import kv_table, new_table


def _compact(value: Any) -> str:
    if not value:
        return "[dim]-[/dim]"
    if isinstance(value, dict):
        return escape(", ".join(f"{k}={v}" for k, v in value.items()))
    if isinstance(value, list):
        return escape(", ".join(str(v) for v in value))
    return escape(str(value))


# ------------------------------------------------------------------ people


def people_table(items: list[dict[str, Any]]) -> None:
    table = new_table("Email", "Name", "Role", "Status", "Login", "Last login", "ID")
    for p in items:
        table.add_row(
            dash(p.get("email")),
            dash(p.get("display_name")),
            role(p.get("role")),
            status(p.get("status")),
            login_label(p),
            relative_time(p.get("last_login_at")),
            f"[dim]{escape(str(p.get('id')))}[/dim]",
        )
    out.print(table)


def person_detail(p: dict[str, Any]) -> None:
    rows = [
        ("Name", dash(p.get("display_name"))),
        ("Email", dash(p.get("email"))),
        ("Role", role(p.get("role"))),
        ("Status", status(p.get("status"))),
        ("Login", login_label(p)),
        ("Last login", relative_time(p.get("last_login_at"))),
        ("Created", relative_time(p.get("created_at"))),
        ("ID", dash(p.get("id"))),
    ]
    if "capabilities" in p:
        rows.append(("Capabilities", _compact(p.get("capabilities"))))
    out.print(kv_table(rows))


# ------------------------------------------------------------------ connections


def connections_table(items: list[dict[str, Any]]) -> None:
    table = new_table(
        "Name", "Type", "AWS account", "Region", "Status", "Accounts", "Key", "Verified", "ID"
    )
    for c in items:
        table.add_row(
            dash(c.get("name")),
            dash(c.get("type")),
            dash(c.get("management_account_id")),
            dash(c.get("region")),
            status(c.get("status")),
            dash(c.get("account_count")),
            dash(c.get("key_hint")),
            relative_time(c.get("last_verified_at")),
            f"[dim]{escape(str(c.get('id')))}[/dim]",
        )
    out.print(table)


def connection_detail(c: dict[str, Any]) -> None:
    rows = [
        ("Name", dash(c.get("name"))),
        ("Type", dash(c.get("type"))),
        ("Provider", dash(c.get("provider"))),
        ("Auth", dash(c.get("auth_method"))),
        ("AWS account", dash(c.get("management_account_id"))),
        ("Region", dash(c.get("region"))),
        ("Read role", dash(c.get("read_role_name"))),
        ("Write role", dash(c.get("write_role_name"))),
        ("Access key", dash(c.get("key_hint"))),
        ("Status", status(c.get("status"))),
        ("Last verified", relative_time(c.get("last_verified_at"))),
        ("Accounts", dash(c.get("account_count"))),
        ("ID", dash(c.get("id"))),
    ]
    if c.get("last_error"):
        rows.insert(10, ("Last error", f"[red]{escape(str(c['last_error']))}[/red]"))
    out.print(kv_table(rows))


# ------------------------------------------------------------------ accounts


def accounts_table(items: list[dict[str, Any]]) -> None:
    table = new_table(
        "Name", "Account ID", "Environment", "Risk", "Source", "Mgmt", "Status", "Last snapshot"
    )
    for a in items:
        source = a.get("environment_source")
        table.add_row(
            dash(a.get("name")),
            dash(a.get("external_id")),
            dash(a.get("environment_name")),
            risk(a.get("risk_level")),
            f"[dim]{escape(source)}[/dim]" if source == "unclassified" else dash(source),
            yes_star(a.get("is_management")),
            status(a.get("status")),
            relative_time(a.get("last_snapshot_at")),
        )
    out.print(table)


def account_detail(a: dict[str, Any]) -> None:
    rows = [
        ("Name", dash(a.get("name"))),
        ("Account ID", dash(a.get("external_id"))),
        ("Email", dash(a.get("email"))),
        ("Connection", dash(a.get("connection_name"))),
        ("Management", "[yellow]★ yes[/yellow]" if a.get("is_management") else "no"),
        ("OU path", dash(a.get("ou_path"))),
        ("Tags", _compact(a.get("tags"))),
        ("Environment", dash(a.get("environment_name"))),
        ("Risk", risk(a.get("risk_level"))),
        ("Source", dash(a.get("environment_source"))),
        ("Status", status(a.get("status"))),
        ("Discovered", relative_time(a.get("last_discovered_at"))),
        ("Last snapshot", relative_time(a.get("last_snapshot_at"))),
        ("ID", dash(a.get("id"))),
    ]
    out.print(kv_table(rows))


def principals_table(items: list[dict[str, Any]]) -> None:
    table = new_table("Name", "Type", "Policies", "Groups", "Keys", "Last used", "Created")
    for p in items:
        keys = p.get("access_keys") or []
        active = sum(1 for k in keys if k.get("status") == "Active")
        name = escape(str(p.get("name")))
        if p.get("is_service_linked"):
            name += " [dim](service-linked)[/dim]"
        table.add_row(
            name,
            dash(p.get("principal_type")),
            _compact(p.get("attached_policies")),
            _compact(p.get("groups")),
            f"{active}/{len(keys)} active" if keys else "[dim]-[/dim]",
            relative_time(p.get("last_used_at")),
            relative_time(p.get("aws_created_at")),
        )
    out.print(table)


# ------------------------------------------------------------------ environments & rules


def environments_table(items: list[dict[str, Any]]) -> None:
    table = new_table("Name", "Risk", "Accounts", "Description")
    for e in items:
        table.add_row(
            dash(e.get("name")),
            risk(e.get("risk_level")),
            dash(e.get("account_count")),
            dash(e.get("description")),
        )
    out.print(table)


def environment_detail(e: dict[str, Any]) -> None:
    out.print(
        kv_table(
            [
                ("Name", dash(e.get("name"))),
                ("Risk", risk(e.get("risk_level"))),
                ("Description", dash(e.get("description"))),
                ("Accounts", dash(e.get("account_count"))),
                ("ID", dash(e.get("id"))),
            ]
        )
    )


def rules_table(items: list[dict[str, Any]]) -> None:
    table = new_table("#", "Match type", "Key", "Value", "Environment")
    for r in items:
        table.add_row(
            dash(r.get("priority")),
            dash(r.get("match_type")),
            dash(r.get("match_key")),
            dash(r.get("match_value")),
            dash(r.get("environment_name")),
        )
    out.print(table)


# ------------------------------------------------------------------ jobs & audit


def job_detail(j: dict[str, Any]) -> None:
    rows = [
        ("Job", dash(j.get("id"))),
        ("Type", dash(j.get("type"))),
        ("Status", status(j.get("status"))),
        ("Attempts", f"{j.get('attempts', 0)}/{j.get('max_attempts', '?')}"),
        ("Created", relative_time(j.get("created_at"))),
        ("Finished", relative_time(j.get("finished_at"), never="-")),
    ]
    if j.get("result"):
        rows.append(("Result", _compact(j.get("result"))))
    if j.get("last_error"):
        rows.append(("Last error", f"[red]{escape(str(j['last_error']))}[/red]"))
    out.print(kv_table(rows))


def audit_table(items: list[dict[str, Any]]) -> None:
    table = new_table("When", "Actor", "Action", "Target", "Details")
    for e in items:
        actor = e.get("actor_email") or e.get("actor_type") or "-"
        target = e.get("target_type")
        if target and e.get("target_id"):
            target = f"{target}:{e['target_id']}"
        details = e.get("details")
        table.add_row(
            relative_time(e.get("occurred_at")),
            escape(str(actor)),
            f"[bold]{escape(str(e.get('action')))}[/bold]",
            dash(target),
            escape(json.dumps(details, separators=(",", ":"))) if details else "[dim]-[/dim]",
        )
    out.print(table)
