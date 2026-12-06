"""Turn the names/emails users type into the IDs the API wants."""

from __future__ import annotations

import re
import uuid
from typing import Any

from rolemgr_cli.client import ApiClient
from rolemgr_cli.errors import CliError

ACCOUNT_ID_RE = re.compile(r"^\d{12}$")


def is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _pick(matches: list[dict[str, Any]], what: str, ref: str, label: str) -> dict[str, Any]:
    if not matches:
        raise CliError(f"No {what} named {ref!r}.")
    if len(matches) > 1:
        options = ", ".join(f"{m.get(label)} ({m.get('id')})" for m in matches)
        raise CliError(f"{ref!r} matches several {what}s: {options}", hint="Use the ID instead.")
    return matches[0]


def person(client: ApiClient, ref: str) -> dict[str, Any]:
    """Accepts a person ID or an email address."""
    if is_uuid(ref):
        return client.get(f"/people/{ref}")
    if "@" not in ref:
        raise CliError(f"{ref!r} is neither a person ID nor an email address.")
    email = ref.strip().lower()
    for p in client.iter_pages("/people", {"q": email}):
        if str(p.get("email", "")).lower() == email:
            return p
    raise CliError(f"No person with email {ref!r}.")


def person_id(client: ApiClient, ref: str) -> str:
    return ref if is_uuid(ref) else person(client, ref)["id"]


def connection_id(client: ApiClient, ref: str) -> str:
    if is_uuid(ref):
        return ref
    matches = [c for c in client.iter_pages("/connections") if c.get("name") == ref]
    return _pick(matches, "connection", ref, "name")["id"]


def account_id(client: ApiClient, ref: str) -> str:
    """Accepts an account UUID, a 12-digit AWS account id, or an account name."""
    if is_uuid(ref):
        return ref
    field = "external_id" if ACCOUNT_ID_RE.match(ref) else "name"
    matches = [a for a in client.iter_pages("/accounts") if a.get(field) == ref]
    return _pick(matches, "account", ref, "name")["id"]


def environment(client: ApiClient, ref: str) -> dict[str, Any]:
    for e in client.iter_pages("/environments"):
        if ref in (e.get("id"), e.get("name")):
            return e
    raise CliError(f"No environment named {ref!r}.", hint="See `rolemgr environments list`.")
