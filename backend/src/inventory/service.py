"""Inventory: environments, classification rules, accounts and account discovery."""

import fnmatch
import logging
import re
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from src.audit.service import record
from src.auth.deps import CurrentUser
from src.common.errors import Conflict, NotFound, ValidationFailed
from src.common.pagination import paginate
from src.common.time import utcnow
from src.connections.models import Connection
from src.connectors.aws import sessions
from src.connectors.aws.organizations import (
    DiscoveredAccount,
    describe_single_account,
    list_org_accounts,
)
from src.inventory.models import Account, Environment, EnvironmentRule
from src.inventory.schemas import (
    AccountOut,
    EnvironmentCreate,
    EnvironmentOut,
    EnvironmentPatch,
    RuleIn,
    RuleOut,
)
from src.jobs.service import enqueue

log = logging.getLogger(__name__)

SNAPSHOT_JOB = "snapshot.account"
UNCLASSIFIED = "unclassified"


# --- environments ------------------------------------------------------------------------

def _env_counts(db: Session) -> dict[uuid.UUID, int]:
    rows = db.execute(
        select(Account.environment_id, func.count(Account.id))
        .where(Account.environment_id.is_not(None))
        .group_by(Account.environment_id)
    )
    return {env_id: n for env_id, n in rows}


def env_out(env: Environment, counts: dict[uuid.UUID, int]) -> EnvironmentOut:
    out = EnvironmentOut.model_validate(env)
    out.account_count = counts.get(env.id, 0)
    return out


def list_environments(db: Session) -> list[EnvironmentOut]:
    counts = _env_counts(db)
    return [env_out(e, counts) for e in db.scalars(select(Environment).order_by(Environment.name))]


def get_environment(db: Session, env_id: uuid.UUID) -> Environment:
    env = db.get(Environment, env_id)
    if env is None:
        raise NotFound("Environment not found", code="environment_not_found")
    return env


def environment_by_name(db: Session, name: str) -> Environment:
    env = db.scalar(select(Environment).where(Environment.name == name))
    if env is None:
        raise ValidationFailed(f"Unknown environment '{name}'", code="unknown_environment",
                               details={"environment": name})
    return env


def _ensure_name_free(db: Session, name: str, exclude: uuid.UUID | None = None) -> None:
    stmt = select(Environment.id).where(Environment.name == name)
    if exclude is not None:
        stmt = stmt.where(Environment.id != exclude)
    if db.scalar(stmt) is not None:
        raise Conflict(f"An environment named '{name}' already exists",
                       code="environment_name_taken")


def create_environment(db: Session, actor: CurrentUser, body: EnvironmentCreate) -> EnvironmentOut:
    if body.name == UNCLASSIFIED:
        raise ValidationFailed("'unclassified' is reserved", code="validation_error")
    _ensure_name_free(db, body.name)
    env = Environment(name=body.name, risk_level=body.risk_level, description=body.description)
    db.add(env)
    db.flush()
    record(db, actor=actor, action="environment.created", target_type="environment",
           target_id=str(env.id), details={"name": env.name, "risk_level": env.risk_level})
    db.commit()
    return env_out(env, {})


def update_environment(
    db: Session, actor: CurrentUser, env_id: uuid.UUID, body: EnvironmentPatch
) -> EnvironmentOut:
    env = get_environment(db, env_id)
    changes: dict[str, Any] = {}
    if body.name is not None and body.name != env.name:
        if body.name == UNCLASSIFIED:
            raise ValidationFailed("'unclassified' is reserved", code="validation_error")
        _ensure_name_free(db, body.name, exclude=env.id)
    for field in body.model_fields_set:
        value = getattr(body, field)
        if field != "description" and value is None:
            continue
        if value != getattr(env, field):
            changes[field] = {"from": getattr(env, field), "to": value}
            setattr(env, field, value)
    if changes:
        record(db, actor=actor, action="environment.updated", target_type="environment",
               target_id=str(env.id), details={"changes": changes})
        db.commit()
    return env_out(env, _env_counts(db))


def delete_environment(db: Session, actor: CurrentUser, env_id: uuid.UUID) -> None:
    env = get_environment(db, env_id)
    used_by_account = db.scalar(select(func.count(Account.id)).where(
        Account.environment_id == env.id))
    used_by_rule = db.scalar(select(func.count(EnvironmentRule.id)).where(
        EnvironmentRule.environment_id == env.id))
    if used_by_account or used_by_rule:
        raise Conflict(
            f"Environment '{env.name}' is used by {used_by_account} account(s) "
            f"and {used_by_rule} rule(s)",
            code="environment_in_use",
            details={"accounts": used_by_account, "rules": used_by_rule},
        )
    record(db, actor=actor, action="environment.deleted", target_type="environment",
           target_id=str(env.id), details={"name": env.name})
    db.delete(env)
    db.commit()


# --- rules and classification ------------------------------------------------------------

def rule_out(rule: EnvironmentRule) -> RuleOut:
    return RuleOut(id=rule.id, priority=rule.priority, match_type=rule.match_type,
                   match_key=rule.match_key, match_value=rule.match_value,
                   environment_id=rule.environment_id, environment_name=rule.environment.name)


def list_rules(db: Session) -> list[EnvironmentRule]:
    return list(db.scalars(select(EnvironmentRule).order_by(EnvironmentRule.priority)))


def rule_matches(rule: EnvironmentRule | RuleIn, account: Account) -> bool:
    """One rule against one account. The match types are documented in the contract."""
    if rule.match_type == "tag":
        return (account.tags or {}).get(rule.match_key or "") == rule.match_value
    if rule.match_type == "ou_path":
        return account.ou_path is not None and fnmatch.fnmatchcase(
            account.ou_path, rule.match_value
        )
    if rule.match_type == "name_regex":
        try:
            return re.fullmatch(rule.match_value, account.name) is not None
        except re.error:
            return False
    if rule.match_type == "account_id":
        return account.external_id == rule.match_value
    return False


def classify(account: Account, rules: Sequence[EnvironmentRule]) -> uuid.UUID | None:
    """First matching rule (by priority) wins; None when nothing matches."""
    for rule in rules:
        if rule_matches(rule, account):
            return rule.environment_id
    return None


def apply_classification(account: Account, rules: Sequence[EnvironmentRule]) -> bool:
    """Reclassify a non-manual account. Returns True if its environment changed."""
    if account.environment_source == "manual":
        return False
    env_id = classify(account, rules)
    source = "rule" if env_id else "unclassified"
    changed = (env_id, source) != (account.environment_id, account.environment_source)
    account.environment_id, account.environment_source = env_id, source
    return changed


def reclassify_all(db: Session) -> int:
    rules = list_rules(db)
    changed = 0
    for account in db.scalars(select(Account).where(Account.environment_source != "manual")):
        if apply_classification(account, rules):
            changed += 1
    return changed


def _validate_rule(index: int, rule: RuleIn) -> None:
    def bad(msg: str) -> ValidationFailed:
        return ValidationFailed(f"Rule {index}: {msg}", code="invalid_rule",
                                details={"index": index})

    if rule.match_type == "tag" and not rule.match_key:
        raise bad("a 'tag' rule needs match_key (the tag name)")
    if rule.match_type == "name_regex":
        try:
            re.compile(rule.match_value)
        except re.error as exc:
            raise bad(f"invalid regular expression: {exc}") from exc
    if rule.match_type == "account_id" and not re.fullmatch(r"\d{12}", rule.match_value):
        raise bad("an 'account_id' rule needs a 12-digit account id")


def replace_rules(
    db: Session, actor: CurrentUser, rules: list[RuleIn]
) -> tuple[list[EnvironmentRule], int]:
    envs = {e.name: e for e in db.scalars(select(Environment))}
    for i, rule in enumerate(rules):
        if rule.environment not in envs:
            raise ValidationFailed(f"Rule {i}: unknown environment '{rule.environment}'",
                                   code="unknown_environment",
                                   details={"index": i, "environment": rule.environment})
        _validate_rule(i, rule)

    db.execute(delete(EnvironmentRule))
    db.flush()
    new = [
        EnvironmentRule(
            priority=i, match_type=r.match_type,
            match_key=r.match_key if r.match_type == "tag" else None,
            match_value=r.match_value, environment_id=envs[r.environment].id,
        )
        for i, r in enumerate(rules)
    ]
    db.add_all(new)
    db.flush()
    db.expire_all()
    reclassified = reclassify_all(db)
    record(db, actor=actor, action="environment_rules.replaced", target_type="environment_rules",
           details={"rules": [r.model_dump() for r in rules], "reclassified": reclassified})
    db.commit()
    return list_rules(db), reclassified


# --- accounts ----------------------------------------------------------------------------

def account_out(account: Account) -> AccountOut:
    env = account.environment
    return AccountOut(
        id=account.id, connection_id=account.connection_id,
        connection_name=account.connection.name, external_id=account.external_id,
        name=account.name, email=account.email, ou_path=account.ou_path,
        tags=account.tags or {}, environment_id=account.environment_id,
        environment_name=env.name if env else None, risk_level=env.risk_level if env else None,
        environment_source=account.environment_source, is_management=account.is_management,
        status=account.status, last_discovered_at=account.last_discovered_at,
        last_snapshot_at=account.last_snapshot_at,
    )


def get_account(db: Session, account_id: uuid.UUID) -> Account:
    account = db.get(Account, account_id)
    if account is None:
        raise NotFound("Account not found", code="account_not_found")
    return account


def list_accounts(
    db: Session,
    *,
    connection_id: uuid.UUID | None,
    environment: str | None,
    limit: int | None,
    cursor: str | None,
) -> tuple[list[Account], str | None]:
    stmt = select(Account)
    if connection_id is not None:
        stmt = stmt.where(Account.connection_id == connection_id)
    if environment == UNCLASSIFIED:
        stmt = stmt.where(Account.environment_id.is_(None))
    elif environment:
        stmt = stmt.where(Account.environment_id == environment_by_name(db, environment).id)
    return paginate(db, stmt, Account.id, limit, cursor)


def set_account_environment(
    db: Session, actor: CurrentUser, account_id: uuid.UUID, environment: str | None
) -> Account:
    account = get_account(db, account_id)
    before = account.environment.name if account.environment else None
    if environment is None:
        account.environment_source = "unclassified"
        apply_classification(account, list_rules(db))
    else:
        env = environment_by_name(db, environment)
        account.environment_id, account.environment_source = env.id, "manual"
    db.flush()
    db.refresh(account)
    after = account.environment.name if account.environment else None
    record(db, actor=actor, action="account.environment_set", target_type="account",
           target_id=str(account.id),
           details={"account": account.external_id, "from": before, "to": after,
                    "source": account.environment_source})
    db.commit()
    return account


def request_refresh(db: Session, actor: CurrentUser, account_id: uuid.UUID) -> uuid.UUID:
    account = get_account(db, account_id)
    job = enqueue(db, SNAPSHOT_JOB, {"account_id": str(account.id), "trigger": "manual"})
    record(db, actor=actor, action="account.refresh_requested", target_type="account",
           target_id=str(account.id), details={"account": account.external_id,
                                                "job_id": str(job.id)})
    db.commit()
    return job.id


# --- discovery (job: inventory.discover) --------------------------------------------------

class DiscoveryFailed(RuntimeError):
    pass


def _fetch_accounts(conn: Connection) -> list[DiscoveredAccount]:
    session = sessions.assume(conn, conn.management_account_id, "read",
                              sessions.SYSTEM_IDENTITY)
    if conn.type == "aws_org":
        return list_org_accounts(session)
    return [describe_single_account(session, conn.management_account_id)]


def discover_accounts(db: Session, connection_id: uuid.UUID) -> dict[str, int]:
    """Upsert the connection's accounts, classify them and queue a snapshot for each active one.
    On an AWS failure the connection is marked `error` (committed) and DiscoveryFailed raised."""
    result = {"accounts_found": 0, "accounts_new": 0, "snapshots_queued": 0}
    conn = db.get(Connection, connection_id)
    if conn is None or conn.status == "disabled":
        log.info("discovery skipped for connection %s (missing or disabled)", connection_id)
        return result

    try:
        found = _fetch_accounts(conn)
    except (sessions.AwsCallError, *sessions.AWS_ERRORS) as exc:
        err = exc if isinstance(exc, sessions.AwsCallError) else sessions.aws_error(exc)
        conn.status = "error"
        conn.last_error = f"Discovery failed: {err.code}: {err.message}"[:2000]
        db.commit()
        raise DiscoveryFailed(conn.last_error) from exc

    now = utcnow()
    rules = list_rules(db)
    existing = {a.external_id: a for a in db.scalars(
        select(Account).where(Account.connection_id == conn.id))}
    seen: set[str] = set()
    new_accounts: list[Account] = []
    for item in found:
        seen.add(item.account_id)
        account = existing.get(item.account_id)
        if account is None:
            account = Account(connection_id=conn.id, external_id=item.account_id,
                              environment_source="unclassified")
            db.add(account)
            new_accounts.append(account)
        account.name = item.name
        account.email = item.email
        account.ou_path = item.ou_path
        account.tags = dict(item.tags)
        account.is_management = item.is_management
        account.status = item.status
        account.last_discovered_at = now
        apply_classification(account, rules)
    for external_id, account in existing.items():
        if external_id not in seen and account.status != "closed":
            account.status = "closed"
    db.flush()

    for account in new_accounts:
        record(db, actor_type="system", action="account.discovered", target_type="account",
               target_id=str(account.id),
               details={"connection": conn.name, "account_id": account.external_id,
                        "name": account.name, "is_management": account.is_management})

    queued = 0
    active = db.scalars(select(Account).where(Account.connection_id == conn.id,
                                              Account.status == "active"))
    for account in active:
        enqueue(db, SNAPSHOT_JOB, {"account_id": str(account.id), "trigger": "schedule"})
        queued += 1

    if conn.status == "error":
        conn.status, conn.last_error = "active", None
    db.commit()
    result.update(accounts_found=len(found), accounts_new=len(new_accounts),
                  snapshots_queued=queued)
    return result


def active_discovery_targets(db: Session) -> list[Connection]:
    """Connections the scheduler should rediscover: everything that isn't disabled or pending."""
    return list(db.scalars(select(Connection).where(
        or_(Connection.status == "active", Connection.status == "error"))))
