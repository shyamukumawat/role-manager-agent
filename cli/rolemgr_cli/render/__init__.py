"""Output helpers: rich consoles, tables, formatting and error display."""

from rolemgr_cli.render.console import err, out
from rolemgr_cli.render.errors import render_exception
from rolemgr_cli.render.fmt import (
    dash,
    login_label,
    relative_time,
    risk,
    role,
    status,
    yes_star,
)
from rolemgr_cli.render.output import (
    emit,
    emit_list,
    emit_ok,
    is_json,
    kv_table,
    more_hint,
    new_table,
    print_json,
    success,
)

__all__ = [
    "dash",
    "emit",
    "emit_list",
    "emit_ok",
    "err",
    "is_json",
    "kv_table",
    "login_label",
    "more_hint",
    "new_table",
    "out",
    "print_json",
    "relative_time",
    "render_exception",
    "risk",
    "role",
    "status",
    "success",
    "yes_star",
]
