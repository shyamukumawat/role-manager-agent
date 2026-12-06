"""Account discovery: AWS Organizations (aws_org) or a single account (aws_account)."""

from dataclasses import dataclass, field
from typing import Any

import boto3

from src.connectors.aws import sessions


@dataclass
class DiscoveredAccount:
    account_id: str
    name: str
    email: str | None = None
    status: str = "active"  # active | suspended
    ou_path: str | None = None
    tags: dict[str, str] = field(default_factory=dict)
    is_management: bool = False


_STATUS_MAP = {"ACTIVE": "active", "SUSPENDED": "suspended", "PENDING_CLOSURE": "suspended"}


def _ou_path(org: Any, account_id: str, ou_names: dict[str, str]) -> str:
    """Walk ListParents up to the root; returns e.g. `/Workloads/Engg` (`/` under the root)."""
    names: list[str] = []
    child = account_id
    for _ in range(10):  # AWS allows at most 5 OU levels
        parents = org.list_parents(ChildId=child).get("Parents", [])
        if not parents or parents[0]["Type"] == "ROOT":
            break
        ou_id = parents[0]["Id"]
        if ou_id not in ou_names:
            ou = org.describe_organizational_unit(OrganizationalUnitId=ou_id)
            ou_names[ou_id] = ou["OrganizationalUnit"]["Name"]
        names.append(ou_names[ou_id])
        child = ou_id
    return "/" + "/".join(reversed(names))


def _tags(org: Any, account_id: str) -> dict[str, str]:
    tags: dict[str, str] = {}
    for page in org.get_paginator("list_tags_for_resource").paginate(ResourceId=account_id):
        for tag in page.get("Tags", []):
            tags[tag["Key"]] = tag["Value"]
    return tags


def list_org_accounts(session: boto3.Session) -> list[DiscoveredAccount]:
    """All accounts of the organization, with OU path, tags and the management flag.
    `session` must be the read role in the management account. Raises botocore errors."""
    org = sessions.client(session, "organizations")
    master_id = org.describe_organization()["Organization"]["MasterAccountId"]
    ou_names: dict[str, str] = {}
    found: list[DiscoveredAccount] = []
    for page in org.get_paginator("list_accounts").paginate():
        for acct in page.get("Accounts", []):
            acct_id = acct["Id"]
            found.append(
                DiscoveredAccount(
                    account_id=acct_id,
                    name=acct.get("Name") or acct_id,
                    email=acct.get("Email"),
                    status=_STATUS_MAP.get(acct.get("Status", "ACTIVE"), "active"),
                    ou_path=_ou_path(org, acct_id, ou_names),
                    tags=_tags(org, acct_id),
                    is_management=acct_id == master_id,
                )
            )
    return found


def describe_single_account(session: boto3.Session, account_id: str) -> DiscoveredAccount:
    """An `aws_account` connection: just the caller's own account. Its name is the IAM
    account alias when there is one, else the account id."""
    name = account_id
    try:
        aliases = sessions.client(session, "iam").list_account_aliases().get("AccountAliases")
        if aliases:
            name = aliases[0]
    except sessions.AWS_ERRORS:
        pass  # the alias is cosmetic; the read role may not allow it
    return DiscoveredAccount(account_id=account_id, name=name)
