"""IAM snapshot fetch (read-only) and trust-policy parsing.

`fetch_iam(session)` returns plain data; persisting it is `src.snapshot.service`'s job.
Access keys: metadata only. AWS never returns a key's secret after creation anyway.
"""

import json
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import boto3

from src.connectors.aws import sessions

# Customer-managed policies come with their documents; AWS-managed ones are recorded by
# name/ARN from the attachments only (there are 1000+ of them and their content is public).
_AUTH_FILTER = ["User", "Role", "Group", "LocalManagedPolicy"]


@dataclass
class IamData:
    users: list[dict[str, Any]] = field(default_factory=list)
    groups: list[dict[str, Any]] = field(default_factory=list)
    roles: list[dict[str, Any]] = field(default_factory=list)
    policies: list[dict[str, Any]] = field(default_factory=list)  # customer-managed
    access_keys: list[dict[str, Any]] = field(default_factory=list)


def _doc(value: Any) -> Any:
    """Policy documents are JSON; botocore usually decodes them, but be defensive."""
    if isinstance(value, str):
        try:
            return json.loads(urllib.parse.unquote(value))
        except ValueError:
            return {"raw": value}
    return value


def _tags(items: list[dict[str, str]] | None) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in items or []}


def _attached(items: list[dict[str, str]] | None) -> list[dict[str, str]]:
    return [{"arn": p["PolicyArn"], "name": p["PolicyName"]} for p in items or []]


def _inline(items: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [{"name": p["PolicyName"], "document": _doc(p.get("PolicyDocument"))}
            for p in items or []]


def _boundary(item: dict[str, Any]) -> str | None:
    return (item.get("PermissionsBoundary") or {}).get("PermissionsBoundaryArn")


def fetch_iam(session: boto3.Session) -> IamData:
    """Read users, groups, roles, policies and access-key metadata. Raises botocore errors."""
    iam = sessions.client(session, "iam")
    data = IamData()
    for page in iam.get_paginator("get_account_authorization_details").paginate(
        Filter=_AUTH_FILTER
    ):
        for u in page.get("UserDetailList", []):
            data.users.append({
                "arn": u["Arn"], "name": u["UserName"], "path": u.get("Path", "/"),
                "unique_id": u.get("UserId"), "created": u.get("CreateDate"),
                "tags": _tags(u.get("Tags")), "boundary_arn": _boundary(u),
                "attached": _attached(u.get("AttachedManagedPolicies")),
                "inline": _inline(u.get("UserPolicyList")),
                "groups": list(u.get("GroupList", [])),
                "last_used": None,
            })
        for g in page.get("GroupDetailList", []):
            data.groups.append({
                "arn": g["Arn"], "name": g["GroupName"], "path": g.get("Path", "/"),
                "unique_id": g.get("GroupId"), "created": g.get("CreateDate"),
                "tags": {}, "boundary_arn": None,
                "attached": _attached(g.get("AttachedManagedPolicies")),
                "inline": _inline(g.get("GroupPolicyList")),
                "last_used": None,
            })
        for r in page.get("RoleDetailList", []):
            path = r.get("Path", "/")
            data.roles.append({
                "arn": r["Arn"], "name": r["RoleName"], "path": path,
                "unique_id": r.get("RoleId"), "created": r.get("CreateDate"),
                "tags": _tags(r.get("Tags")), "boundary_arn": _boundary(r),
                "attached": _attached(r.get("AttachedManagedPolicies")),
                "inline": _inline(r.get("RolePolicyList")),
                "trust_policy": _doc(r.get("AssumeRolePolicyDocument")),
                "is_service_linked": path.startswith("/aws-service-role/"),
                "last_used": (r.get("RoleLastUsed") or {}).get("LastUsedDate"),
            })
        for p in page.get("Policies", []):
            versions = p.get("PolicyVersionList", [])
            default = next((v for v in versions if v.get("IsDefaultVersion")), None)
            data.policies.append({
                # moto omits PolicyName here; real AWS returns it. The ARN ends with the name.
                "arn": p["Arn"], "name": p.get("PolicyName") or p["Arn"].rsplit("/", 1)[-1],
                "default_version_id": p.get("DefaultVersionId"),
                "document": _doc(default.get("Document")) if default else None,
            })

    # Console password last use (not part of the authorization details).
    password_used: dict[str, datetime] = {}
    for page in iam.get_paginator("list_users").paginate():
        for u in page.get("Users", []):
            if u.get("PasswordLastUsed"):
                password_used[u["UserName"]] = u["PasswordLastUsed"]

    for user in data.users:
        last = [password_used[user["name"]]] if user["name"] in password_used else []
        for page in iam.get_paginator("list_access_keys").paginate(UserName=user["name"]):
            for k in page.get("AccessKeyMetadata", []):
                used = iam.get_access_key_last_used(AccessKeyId=k["AccessKeyId"]).get(
                    "AccessKeyLastUsed", {}
                )
                used_at = used.get("LastUsedDate")
                if isinstance(used_at, datetime):
                    last.append(used_at)
                else:
                    used_at = None
                data.access_keys.append({
                    "user_name": user["name"],
                    "access_key_id": k["AccessKeyId"],
                    "status": k.get("Status", "Active"),
                    "created": k.get("CreateDate"),
                    "last_used_at": used_at,
                    "last_used_service": _na(used.get("ServiceName")),
                    "last_used_region": _na(used.get("Region")),
                })
        user["last_used"] = max(last) if last else None
    return data


def _na(value: str | None) -> str | None:
    return None if value in (None, "", "N/A") else value


# --- trust policies -----------------------------------------------------------------------

def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _classify_aws_principal(value: str) -> tuple[str, str]:
    if value == "*":
        return "wildcard", "*"
    if value.isdigit() and len(value) == 12:
        return "account", value
    if value.startswith("arn:") and value.endswith(":root"):
        return "account", value.split(":")[4]
    return "principal", value


def parse_trust_policy(document: Any) -> list[dict[str, Any]]:
    """Who can assume a role: one entry per trusted party of each Allow statement that grants an
    sts:AssumeRole* action. trusted_type: principal | account | service | federated | wildcard."""
    out: list[dict[str, Any]] = []
    if not isinstance(document, dict):
        return out
    for stmt in _as_list(document.get("Statement")):
        if not isinstance(stmt, dict) or stmt.get("Effect") != "Allow":
            continue
        actions = [a.lower() for a in _as_list(stmt.get("Action"))]
        if actions and not any(a in ("*", "sts:*") or a.startswith("sts:assumerole")
                               for a in actions):
            continue
        conditions = stmt.get("Condition") or {}
        principal = stmt.get("Principal")
        entries: list[tuple[str, str]] = []
        if principal == "*":
            entries.append(("wildcard", "*"))
        elif isinstance(principal, dict):
            for kind, values in principal.items():
                for value in _as_list(values):
                    if kind == "AWS":
                        entries.append(_classify_aws_principal(str(value)))
                    elif kind == "Service":
                        entries.append(("service", str(value)))
                    elif kind == "Federated":
                        entries.append(("federated", str(value)))
                    elif value == "*":
                        entries.append(("wildcard", "*"))
                    else:
                        entries.append(("principal", str(value)))
        for trusted_type, trusted_value in entries:
            out.append({"trusted_type": trusted_type, "trusted_value": trusted_value,
                        "conditions": conditions})
    return out
