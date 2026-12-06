"""IAM snapshot tools: principals, effective access, policies, access-key hygiene, people."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from src.agent.interface import TurnContext
from src.agent.tools.base import (
    Tool,
    ToolOutput,
    account_brief,
    error,
    iso,
    plural,
    resolve_account,
    result,
)
from src.common import capabilities as caps
from src.common.time import as_utc, utcnow
from src.inventory.models import Account
from src.people.service import list_people as people_query
from src.snapshot.models import (
    IamAccessKey,
    IamAttachment,
    IamGroupMember,
    IamPolicy,
    IamPrincipal,
    IamTrust,
)

PrincipalType = Literal["user", "role", "group"]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _short_name(arn: str) -> str:
    return arn.rsplit("/", 1)[-1] if "/" in arn else arn


def _data_as_of(accounts: list[Account]) -> str | None:
    times = [as_utc(a.last_snapshot_at) for a in accounts if a.last_snapshot_at]
    return iso(min(times)) if times else None


# --- find_principals ---------------------------------------------------------------------

class FindPrincipalsInput(_Input):
    query: str = Field(min_length=1, max_length=128,
                       description="Case-insensitive part of the name or ARN; '*' lists all.")
    type: PrincipalType | None = Field(default=None, description="user, role or group.")
    account: str | None = Field(default=None, max_length=128,
                                description="Account name or 12-digit id to search in.")


FIND_LIMIT = 50


def find_principals(ctx: TurnContext, db: Session, args: FindPrincipalsInput) -> ToolOutput:
    stmt = select(IamPrincipal, Account).join(Account, Account.id == IamPrincipal.account_id)
    q = args.query.strip()
    if q and q != "*":
        needle = q.lower()
        stmt = stmt.where(or_(
            func.lower(IamPrincipal.name).contains(needle, autoescape=True),
            func.lower(IamPrincipal.arn).contains(needle, autoescape=True)))
    if args.type:
        stmt = stmt.where(IamPrincipal.principal_type == args.type)
    if args.account:
        stmt = stmt.where(IamPrincipal.account_id == resolve_account(db, args.account).id)
    rows = list(db.execute(stmt.order_by(IamPrincipal.name, IamPrincipal.arn)
                           .limit(FIND_LIMIT + 1)))
    more = len(rows) > FIND_LIMIT
    rows = rows[:FIND_LIMIT]
    items = [{"arn": p.arn, "name": p.name, "type": p.principal_type,
              "account": a.name, "account_id": a.external_id, "path": p.path,
              "tags": p.tags or {}, "is_service_linked": p.is_service_linked,
              "last_used_at": iso(p.last_used_at)} for p, a in rows]
    accounts = list({a.id: a for _, a in rows}.values())
    return result({"principals": items}, list_key="principals", truncated=more,
                  meta={"data_as_of": _data_as_of(accounts)},
                  summary=plural(len(items), "principal") + (" (more exist)" if more else ""))


# --- get_principal_access ----------------------------------------------------------------

class PrincipalAccessInput(_Input):
    arn: str = Field(min_length=20, max_length=2048,
                     description="Exact ARN of the user, role or group (use find_principals "
                                 "to get it).")


def _policy_entry(pol: IamPolicy, via: str) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": pol.name, "type": pol.policy_type, "via": via}
    if pol.arn:
        entry["arn"] = pol.arn
    if pol.policy_type == "aws_managed":
        entry["document"] = None
        entry["note"] = "AWS managed: document not stored (public, well known)"
    else:
        entry["document"] = pol.document
    return entry


def _policies_of(db: Session, principal_id: uuid.UUID, via: str) -> list[dict[str, Any]]:
    attached = db.scalars(select(IamPolicy).join(IamAttachment,
                                                 IamAttachment.policy_id == IamPolicy.id)
                          .where(IamAttachment.principal_id == principal_id)
                          .order_by(IamPolicy.name))
    inline = db.scalars(select(IamPolicy).where(IamPolicy.owner_principal_id == principal_id,
                                                IamPolicy.policy_type == "inline")
                        .order_by(IamPolicy.name))
    return [_policy_entry(p, via) for p in [*attached, *inline]]


def _trust_entry(db: Session, t: IamTrust) -> dict[str, Any]:
    entry: dict[str, Any] = {"trusted_type": t.trusted_type, "trusted_value": t.trusted_value}
    if t.conditions:
        entry["conditions"] = t.conditions
    if t.resolved_principal_id:
        resolved = db.get(IamPrincipal, t.resolved_principal_id)
        if resolved is not None:
            entry["resolved_principal"] = {"arn": resolved.arn, "type": resolved.principal_type}
    return entry


ASSUME_LIMIT = 50


def _assumable_roles(db: Session, p: IamPrincipal, account: Account) -> list[dict[str, Any]]:
    conditions = [IamTrust.resolved_principal_id == p.id,
                  (IamTrust.trusted_type == "principal") & (IamTrust.trusted_value == p.arn),
                  (IamTrust.trusted_type == "account")
                  & (IamTrust.trusted_value == account.external_id),
                  IamTrust.trusted_type == "wildcard"]
    rows = db.execute(
        select(IamTrust, IamPrincipal, Account)
        .join(IamPrincipal, IamPrincipal.id == IamTrust.role_principal_id)
        .join(Account, Account.id == IamPrincipal.account_id)
        .where(or_(*conditions), IamPrincipal.id != p.id)
        .order_by(IamPrincipal.arn).limit(ASSUME_LIMIT * 3))
    seen: dict[str, dict[str, Any]] = {}
    for trust, role, acct in rows:
        if trust.trusted_type == "account":
            via = ("account_trust: the role trusts the whole account; this principal also needs "
                   "sts:AssumeRole on it in its own policies")
        elif trust.trusted_type == "wildcard":
            via = "wildcard_trust: anyone may assume it, subject to conditions"
        else:
            via = "direct_trust"
        item = seen.get(role.arn)
        if item is None and len(seen) < ASSUME_LIMIT:
            item = seen[role.arn] = {"role_arn": role.arn, "role_name": role.name,
                                     "account": acct.name, "account_id": acct.external_id,
                                     "via": [], "conditions": []}
        if item is not None:
            if via not in item["via"]:
                item["via"].append(via)
            if trust.conditions and trust.conditions not in item["conditions"]:
                item["conditions"].append(trust.conditions)
    for item in seen.values():
        if not item["conditions"]:
            del item["conditions"]
    return list(seen.values())


def principal_access(ctx: TurnContext, db: Session, args: PrincipalAccessInput) -> ToolOutput:
    arn = args.arn.strip()
    matches = list(db.execute(select(IamPrincipal, Account)
                              .join(Account, Account.id == IamPrincipal.account_id)
                              .where(IamPrincipal.arn == arn)))
    if not matches:
        hint = list(db.scalars(select(IamPrincipal.arn).where(
            func.lower(IamPrincipal.name) == _short_name(arn).lower()).limit(5)))
        return error("principal_not_found",
                     f"No principal with ARN '{arn}' in the snapshot. Use find_principals.",
                     similar=hint)
    p, account = max(matches, key=lambda r: as_utc(r[1].last_snapshot_at)
                     or utcnow() - timedelta(days=36500))

    policies = _policies_of(db, p.id, "direct")
    groups: list[dict[str, Any]] = []
    if p.principal_type == "user":
        for g in db.scalars(select(IamPrincipal).join(
                IamGroupMember, IamGroupMember.group_principal_id == IamPrincipal.id)
                .where(IamGroupMember.member_principal_id == p.id).order_by(IamPrincipal.name)):
            groups.append({"name": g.name, "arn": g.arn})
            policies.extend(_policies_of(db, g.id, f"group:{g.name}"))
    members: list[str] = []
    if p.principal_type == "group":
        members = list(db.scalars(select(IamPrincipal.arn).join(
            IamGroupMember, IamGroupMember.member_principal_id == IamPrincipal.id)
            .where(IamGroupMember.group_principal_id == p.id).order_by(IamPrincipal.arn)))

    boundary: dict[str, Any] | None = None
    if p.permission_boundary_arn:
        bpol = db.scalars(select(IamPolicy).where(IamPolicy.arn == p.permission_boundary_arn,
                                                  IamPolicy.account_id == p.account_id)).first()
        boundary = {"arn": p.permission_boundary_arn,
                    "document": bpol.document if bpol is not None else None}

    now = utcnow()
    keys = [{"access_key_id": k.access_key_id, "status": k.status,
             "created_at": iso(k.aws_created_at),
             "age_days": (now - as_utc(k.aws_created_at)).days if k.aws_created_at else None,
             "last_used_at": iso(k.last_used_at), "last_used_service": k.last_used_service}
            for k in db.scalars(select(IamAccessKey).where(IamAccessKey.principal_id == p.id)
                                .order_by(IamAccessKey.access_key_id))]

    data: dict[str, Any] = {
        "principal": {"arn": p.arn, "name": p.name, "type": p.principal_type, "path": p.path,
                      "account": account_brief(account), "tags": p.tags or {},
                      "created_at": iso(p.aws_created_at), "last_used_at": iso(p.last_used_at),
                      "is_service_linked": p.is_service_linked},
        "permissions_boundary": boundary,
        "groups": groups,
        "policies": policies,
    }
    if p.principal_type == "group":
        data["members"] = members
    if p.principal_type == "user":
        data["access_keys"] = keys
    if p.principal_type == "role":
        data["trusted_by"] = [_trust_entry(db, t) for t in db.scalars(
            select(IamTrust).where(IamTrust.role_principal_id == p.id)
            .order_by(IamTrust.trusted_type, IamTrust.trusted_value))]
    if p.principal_type in ("user", "role"):
        data["can_assume_roles"] = _assumable_roles(db, p, account)

    parts = [plural(len(policies), "policy").replace("policys", "policies")]
    if groups:
        parts.append(plural(len(groups), "group"))
    if p.principal_type == "user":
        parts.append(plural(len(keys), "key"))
    if data.get("can_assume_roles"):
        parts.append(f"{len(data['can_assume_roles'])} assumable")
    return result(data, list_key="policies", summary=", ".join(parts),
                  meta={"data_as_of": iso(account.last_snapshot_at)})


# --- get_policy --------------------------------------------------------------------------

class GetPolicyInput(_Input):
    name_or_arn: str = Field(min_length=1, max_length=2048,
                             description="Policy ARN, or its name (managed or inline).")
    account: str | None = Field(default=None, max_length=128,
                                description="Account name or 12-digit id, to disambiguate.")


def get_policy(ctx: TurnContext, db: Session, args: GetPolicyInput) -> ToolOutput:
    ref = args.name_or_arn.strip()
    stmt = select(IamPolicy, Account).join(Account, Account.id == IamPolicy.account_id)
    if ref.startswith("arn:"):
        stmt = stmt.where(IamPolicy.arn == ref)
    else:
        stmt = stmt.where(func.lower(IamPolicy.name) == ref.lower())
    if args.account:
        stmt = stmt.where(IamPolicy.account_id == resolve_account(db, args.account).id)
    rows = list(db.execute(stmt.order_by(IamPolicy.arn).limit(50)))
    if not rows:
        return error("policy_not_found", f"No policy '{ref}' in the snapshot.")

    groups: dict[tuple[Any, ...], list[tuple[IamPolicy, Account]]] = {}
    for pol, acct in rows:
        key = ("arn", pol.arn) if pol.arn else ("inline", pol.owner_principal_id, pol.name)
        groups.setdefault(key, []).append((pol, acct))
    if len(groups) > 1:
        candidates = []
        for items in groups.values():
            pol, acct = items[0]
            cand = {"name": pol.name, "type": pol.policy_type, "arn": pol.arn,
                    "account": acct.name, "account_id": acct.external_id}
            if pol.owner_principal_id:
                owner = db.get(IamPrincipal, pol.owner_principal_id)
                cand["owner_arn"] = owner.arn if owner else None
            candidates.append(cand)
        return error("ambiguous_policy",
                     f"{len(candidates)} policies match '{ref}'; ask which one (or pass the "
                     "ARN / account).", candidates=candidates[:20])

    items = next(iter(groups.values()))
    pol, acct = items[0]
    policy_ids = [p.id for p, _ in items]
    attached = [{"arn": pr.arn, "type": pr.principal_type, "account": a.name}
                for pr, a in db.execute(
                    select(IamPrincipal, Account)
                    .join(IamAttachment, IamAttachment.principal_id == IamPrincipal.id)
                    .join(Account, Account.id == IamPrincipal.account_id)
                    .where(IamAttachment.policy_id.in_(policy_ids))
                    .order_by(IamPrincipal.arn).limit(100))]
    data: dict[str, Any] = {
        "name": pol.name, "arn": pol.arn, "type": pol.policy_type,
        "accounts": [account_brief(a) for _, a in items][:20],
        "default_version_id": pol.default_version_id,
        "document": pol.document,
        "attached_to": attached,
    }
    if pol.policy_type == "aws_managed":
        data["note"] = "AWS managed policy: its document is not stored in the snapshot."
    if pol.owner_principal_id:
        owner = db.get(IamPrincipal, pol.owner_principal_id)
        data["inline_owner_arn"] = owner.arn if owner else None
    return result(data, list_key="attached_to",
                  meta={"data_as_of": _data_as_of([a for _, a in items])},
                  summary=f"{pol.name} ({pol.policy_type})")


# --- find_access_key_issues --------------------------------------------------------------

class KeyIssuesInput(_Input):
    older_than_days: int = Field(default=90, ge=1, le=3650,
                                 description="Flag keys created more than this many days ago.")
    unused_days: int = Field(default=30, ge=1, le=3650,
                             description="Flag active keys not used for this many days "
                                         "(or never used and older than that).")
    account: str | None = Field(default=None, max_length=128,
                                description="Only this account (name or 12-digit id).")


KEY_LIMIT = 100


def key_issues(ctx: TurnContext, db: Session, args: KeyIssuesInput) -> ToolOutput:
    now = utcnow()
    stmt = (select(IamAccessKey, IamPrincipal, Account)
            .join(IamPrincipal, IamPrincipal.id == IamAccessKey.principal_id)
            .join(Account, Account.id == IamAccessKey.account_id))
    if args.account:
        stmt = stmt.where(IamAccessKey.account_id == resolve_account(db, args.account).id)
    rows = list(db.execute(stmt.order_by(IamAccessKey.aws_created_at, IamAccessKey.access_key_id)))
    active_per_user: dict[uuid.UUID, int] = {}
    for k, p, _ in rows:
        if k.status == "Active":
            active_per_user[p.id] = active_per_user.get(p.id, 0) + 1

    items: list[dict[str, Any]] = []
    for k, p, a in rows:
        created = as_utc(k.aws_created_at)
        used = as_utc(k.last_used_at)
        age = (now - created).days if created else None
        idle = (now - used).days if used else None
        issues: list[str] = []
        if age is not None and age > args.older_than_days:
            issues.append(f"older_than_{args.older_than_days}_days")
        if k.status == "Active":
            if used is None and (age is None or age > args.unused_days):
                issues.append("never_used")
            elif idle is not None and idle > args.unused_days:
                issues.append(f"unused_{args.unused_days}_days")
            if active_per_user.get(p.id, 0) > 1:
                issues.append("multiple_active_keys")
        else:
            issues.append("inactive_not_deleted")
        if issues:
            items.append({"user": p.name, "user_arn": p.arn, "account": a.name,
                          "account_id": a.external_id, "access_key_id": k.access_key_id,
                          "status": k.status, "created_at": iso(created), "age_days": age,
                          "last_used_at": iso(used), "days_since_last_use": idle,
                          "last_used_service": k.last_used_service, "issues": issues})
    items.sort(key=lambda i: -(i["age_days"] or 0))
    accounts = list({a.id: a for _, _, a in rows}.values())
    more = len(items) > KEY_LIMIT
    return result({"keys_checked": len(rows), "issues": items[:KEY_LIMIT]},
                  list_key="issues", truncated=more,
                  meta={"data_as_of": _data_as_of(accounts),
                        "criteria": {"older_than_days": args.older_than_days,
                                     "unused_days": args.unused_days}},
                  summary=f"{plural(len(items), 'key')} with issues of {len(rows)}")


# --- list_people -------------------------------------------------------------------------

class ListPeopleInput(_Input):
    q: str | None = Field(default=None, max_length=200,
                          description="Part of the name or email.")


def list_people(ctx: TurnContext, db: Session, args: ListPeopleInput) -> ToolOutput:
    rows, cursor = people_query(db, q=args.q or None, limit=50, cursor=None)
    items = [{"display_name": p.display_name, "email": p.email, "role": p.role,
              "kind": p.kind, "status": p.status} for p in rows]
    return result({"people": items}, untrusted=False, list_key="people",
                  truncated=cursor is not None, summary=plural(len(items), "person")
                  .replace("persons", "people"))


TOOLS = [
    Tool("find_principals",
         "Search IAM users, roles and groups in the snapshot by part of their name or ARN. "
         "Returns ARNs to use with get_principal_access.",
         FindPrincipalsInput, caps.ACCESS_READ,
         lambda a: f"Searching principals for '{a.query}'", find_principals),
    Tool("get_principal_access",
         "Everything a principal can do and how: attached and inline policies (also through "
         "groups) with documents, permissions boundary, access keys (metadata only), the trust "
         "policy of a role, and roles in the org this principal can assume.",
         PrincipalAccessInput, caps.ACCESS_READ,
         lambda a: f"Looking up {_short_name(a.arn)}'s access", principal_access),
    Tool("get_policy",
         "Show one IAM policy (by ARN or name): its document, type and who it is attached "
         "to.",
         GetPolicyInput, caps.ACCESS_READ,
         lambda a: f"Reading policy {_short_name(a.name_or_arn)}", get_policy),
    Tool("find_access_key_issues",
         "Find risky IAM access keys: old keys, keys unused for a while or never used, users "
         "with two active keys, inactive keys not deleted.",
         KeyIssuesInput, caps.ACCESS_READ, lambda a: "Checking access keys", key_issues),
    Tool("list_people",
         "List the people known to rolemgr (operators and service owners) with their rolemgr "
         "role. Optional search q.",
         ListPeopleInput, caps.PEOPLE_READ, lambda a: "Listing people", list_people),
]
