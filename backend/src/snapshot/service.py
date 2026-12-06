"""IAM snapshot of one account (job `snapshot.account`) and the principals query."""

import logging
import uuid
from collections import defaultdict
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from src.audit.service import record
from src.common.pagination import paginate
from src.common.time import as_utc, utcnow
from src.connectors.aws import sessions
from src.connectors.aws.iam import IamData, fetch_iam, parse_trust_policy
from src.inventory.models import Account
from src.snapshot.models import (
    IamAccessKey,
    IamAttachment,
    IamGroupMember,
    IamPolicy,
    IamPrincipal,
    IamTrust,
    SnapshotRun,
)
from src.snapshot.schemas import AccessKeyOut, PrincipalOut

log = logging.getLogger(__name__)

EMPTY_RESULT = {"principals": 0, "policies": 0, "access_keys": 0}


class SnapshotFailed(RuntimeError):
    pass


def _dt(value: Any) -> datetime | None:
    return as_utc(value) if isinstance(value, datetime) else None


def _fail(db: Session, account: Account, run: SnapshotRun, message: str, *,
          unreachable: bool) -> None:
    run.status, run.finished_at, run.error = "failed", utcnow(), message[:4000]
    if unreachable:
        account.status = "unreachable"
    record(db, actor_type="system", action="snapshot.failed", target_type="account",
           target_id=str(account.id),
           details={"account_id": account.external_id, "run_id": str(run.id),
                    "unreachable": unreachable, "error": message[:500]})
    db.commit()  # keep the failed run and the account status even though the job raises


def snapshot_account(db: Session, account_id: uuid.UUID, trigger: str = "schedule") -> dict:
    """Assume the read role in the account, read IAM, replace the account's snapshot rows.

    Returns {"principals", "policies", "access_keys"}. On failure, a failed run is recorded and
    committed (the account becomes `unreachable` when AssumeRole fails), then SnapshotFailed is
    raised so the job is retried / marked failed."""
    account = db.get(Account, account_id)
    if account is None:
        log.info("snapshot skipped: account %s no longer exists", account_id)
        return dict(EMPTY_RESULT)
    conn = account.connection
    if conn.status == "disabled" or account.status in ("closed", "suspended"):
        log.info("snapshot skipped for %s (connection %s, account %s)",
                 account.external_id, conn.status, account.status)
        return dict(EMPTY_RESULT)

    run = SnapshotRun(account_id=account.id, status="running", started_at=utcnow(),
                      trigger_type=trigger if trigger in ("schedule", "manual", "post_change")
                      else "schedule")
    db.add(run)
    db.flush()

    try:
        session = sessions.assume(conn, account.external_id, "read", sessions.SYSTEM_IDENTITY)
    except sessions.AwsCallError as exc:
        msg = f"AssumeRole into {exc.role_arn} failed: {exc.code}: {exc.message}"
        _fail(db, account, run, msg, unreachable=True)
        raise SnapshotFailed(msg) from exc

    try:
        data = fetch_iam(session)
    except sessions.AWS_ERRORS as exc:
        err = sessions.aws_error(exc)
        msg = f"Reading IAM failed: {err.code}: {err.message}"
        _fail(db, account, run, msg, unreachable=False)
        raise SnapshotFailed(msg) from exc

    stats = _replace_rows(db, account, run, data)
    now = utcnow()
    run.status, run.finished_at, run.stats = "success", now, stats
    account.last_snapshot_at = now
    if account.status == "unreachable":
        account.status = "active"
    record(db, actor_type="system", action="snapshot.completed", target_type="account",
           target_id=str(account.id),
           details={"account_id": account.external_id, "run_id": str(run.id), **stats})
    db.commit()
    return {k: stats[k] for k in ("principals", "policies", "access_keys")}


def _clear_account(db: Session, account_id: uuid.UUID) -> None:
    principal_ids = select(IamPrincipal.id).where(IamPrincipal.account_id == account_id)
    db.execute(delete(IamAttachment).where(IamAttachment.principal_id.in_(principal_ids)))
    db.execute(delete(IamGroupMember).where(
        IamGroupMember.group_principal_id.in_(principal_ids)))
    db.execute(delete(IamTrust).where(IamTrust.role_principal_id.in_(principal_ids)))
    db.execute(delete(IamAccessKey).where(IamAccessKey.account_id == account_id))
    db.execute(delete(IamPolicy).where(IamPolicy.account_id == account_id))
    db.execute(delete(IamPrincipal).where(IamPrincipal.account_id == account_id))


def _replace_rows(db: Session, account: Account, run: SnapshotRun, data: IamData) -> dict:
    _clear_account(db, account.id)
    db.flush()

    principals: dict[tuple[str, str], IamPrincipal] = {}  # (type, name) -> row
    for ptype, items in (("user", data.users), ("group", data.groups), ("role", data.roles)):
        for item in items:
            p = IamPrincipal(
                account_id=account.id, snapshot_run_id=run.id, principal_type=ptype,
                arn=item["arn"], unique_id=item.get("unique_id"), name=item["name"],
                path=item.get("path") or "/", tags=item.get("tags") or {},
                permission_boundary_arn=item.get("boundary_arn"),
                trust_policy=item.get("trust_policy"),
                is_service_linked=bool(item.get("is_service_linked")),
                aws_created_at=_dt(item.get("created")), last_used_at=_dt(item.get("last_used")),
            )
            db.add(p)
            principals[(ptype, item["name"])] = p
    db.flush()

    policies_by_arn: dict[str, IamPolicy] = {}
    for pol in data.policies:
        row = IamPolicy(account_id=account.id, snapshot_run_id=run.id, arn=pol["arn"],
                        name=pol["name"], policy_type="customer_managed",
                        default_version_id=pol.get("default_version_id"),
                        document=pol.get("document"))
        db.add(row)
        policies_by_arn[pol["arn"]] = row

    inline_count = 0
    attachments: list[tuple[IamPrincipal, IamPolicy]] = []
    for ptype, items in (("user", data.users), ("group", data.groups), ("role", data.roles)):
        for item in items:
            principal = principals[(ptype, item["name"])]
            for att in item.get("attached", []):
                policy = policies_by_arn.get(att["arn"])
                if policy is None:  # AWS-managed (or not returned): record name/ARN only
                    aws_managed = ":aws:policy/" in att["arn"]
                    policy = IamPolicy(account_id=account.id, snapshot_run_id=run.id,
                                       arn=att["arn"], name=att["name"],
                                       policy_type="aws_managed" if aws_managed
                                       else "customer_managed")
                    db.add(policy)
                    policies_by_arn[att["arn"]] = policy
                attachments.append((principal, policy))
            for inline in item.get("inline", []):
                db.add(IamPolicy(account_id=account.id, snapshot_run_id=run.id, arn=None,
                                 name=inline["name"], policy_type="inline",
                                 owner_principal_id=principal.id,
                                 document=inline.get("document")))
                inline_count += 1
    db.flush()
    seen_pairs: set[tuple[uuid.UUID, uuid.UUID]] = set()
    for principal, policy in attachments:
        if (principal.id, policy.id) not in seen_pairs:
            seen_pairs.add((principal.id, policy.id))
            db.add(IamAttachment(principal_id=principal.id, policy_id=policy.id))

    for user in data.users:
        member = principals[("user", user["name"])]
        for group_name in user.get("groups", []):
            group = principals.get(("group", group_name))
            if group is not None:
                db.add(IamGroupMember(group_principal_id=group.id, member_principal_id=member.id))

    trusts = 0
    for role in data.roles:
        role_row = principals[("role", role["name"])]
        for entry in parse_trust_policy(role.get("trust_policy")):
            resolved = None
            if entry["trusted_type"] == "principal":
                resolved = db.scalar(select(IamPrincipal.id).where(
                    IamPrincipal.arn == entry["trusted_value"]).limit(1))
            db.add(IamTrust(role_principal_id=role_row.id, trusted_type=entry["trusted_type"],
                            trusted_value=entry["trusted_value"], resolved_principal_id=resolved,
                            conditions=entry["conditions"]))
            trusts += 1

    for key in data.access_keys:
        owner = principals.get(("user", key["user_name"]))
        if owner is None:
            continue
        db.add(IamAccessKey(
            account_id=account.id, principal_id=owner.id, access_key_id=key["access_key_id"],
            status=key["status"], aws_created_at=_dt(key.get("created")),
            last_used_at=_dt(key.get("last_used_at")),
            last_used_service=key.get("last_used_service"),
            last_used_region=key.get("last_used_region"),
        ))
    db.flush()
    return {
        "principals": len(principals),
        "policies": len(policies_by_arn) + inline_count,
        "access_keys": len(data.access_keys),
        "users": len(data.users), "groups": len(data.groups), "roles": len(data.roles),
        "trusts": trusts,
    }


# --- principals query --------------------------------------------------------------------

def list_principals(
    db: Session, account: Account, *, principal_type: str | None, q: str | None,
    limit: int | None, cursor: str | None,
) -> tuple[list[PrincipalOut], str | None]:
    stmt = select(IamPrincipal).where(IamPrincipal.account_id == account.id)
    if principal_type:
        stmt = stmt.where(IamPrincipal.principal_type == principal_type)
    if q:
        stmt = stmt.where(func.lower(IamPrincipal.name).contains(q.lower(), autoescape=True))
    rows, next_cursor = paginate(db, stmt, IamPrincipal.id, limit, cursor)
    ids = [p.id for p in rows]
    if not ids:
        return [], next_cursor

    policies: dict[uuid.UUID, list[str]] = defaultdict(list)
    for pid, name in db.execute(
        select(IamAttachment.principal_id, IamPolicy.name)
        .join(IamPolicy, IamPolicy.id == IamAttachment.policy_id)
        .where(IamAttachment.principal_id.in_(ids))
        .order_by(IamPolicy.name)
    ):
        policies[pid].append(name)

    groups: dict[uuid.UUID, list[str]] = defaultdict(list)
    for member_id, name in db.execute(
        select(IamGroupMember.member_principal_id, IamPrincipal.name)
        .join(IamPrincipal, IamPrincipal.id == IamGroupMember.group_principal_id)
        .where(IamGroupMember.member_principal_id.in_(ids))
        .order_by(IamPrincipal.name)
    ):
        groups[member_id].append(name)

    keys: dict[uuid.UUID, list[AccessKeyOut]] = defaultdict(list)
    for key in db.scalars(select(IamAccessKey).where(IamAccessKey.principal_id.in_(ids))
                          .order_by(IamAccessKey.access_key_id)):
        keys[key.principal_id].append(AccessKeyOut(
            access_key_id=key.access_key_id, status=key.status,
            aws_created_at=key.aws_created_at, last_used_at=key.last_used_at))

    items = [
        PrincipalOut(
            id=p.id, arn=p.arn, name=p.name, principal_type=p.principal_type, path=p.path,
            tags=p.tags or {}, permission_boundary_arn=p.permission_boundary_arn,
            is_service_linked=p.is_service_linked, aws_created_at=p.aws_created_at,
            last_used_at=p.last_used_at, attached_policies=policies.get(p.id, []),
            groups=groups.get(p.id, []) if p.principal_type == "user" else [],
            access_keys=keys.get(p.id, []) if p.principal_type == "user" else [],
        )
        for p in rows
    ]
    return items, next_cursor
