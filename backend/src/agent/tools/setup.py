"""Setup tools: status, guides, accounts, refresh and the secure credentials request."""

from __future__ import annotations

import uuid
from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.agent.interface import EVENT_CREDENTIALS_REQUEST, TurnContext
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
from src.audit.service import record
from src.common import capabilities as caps
from src.connections.models import Connection
from src.inventory.models import Account, Environment
from src.inventory.service import request_refresh
from src.snapshot.models import SnapshotRun

GUIDES_DIR = Path(__file__).resolve().parent.parent / "guides"
CONNECTION_NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{1,62}$"


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- get_setup_status --------------------------------------------------------------------

class SetupStatusInput(_Input):
    pass


def _last_runs(db: Session) -> tuple[SnapshotRun | None, SnapshotRun | None]:
    ok = db.scalars(select(SnapshotRun).where(SnapshotRun.status == "success")
                    .order_by(SnapshotRun.finished_at.desc()).limit(1)).first()
    failed = db.scalars(select(SnapshotRun).where(SnapshotRun.status == "failed")
                        .order_by(SnapshotRun.started_at.desc()).limit(1)).first()
    return ok, failed


def setup_status(ctx: TurnContext, db: Session, _: SetupStatusInput) -> ToolOutput:
    conns = list(db.scalars(select(Connection).order_by(Connection.name)))
    accounts = list(db.scalars(select(Account).order_by(Account.name)))
    envs = list(db.scalars(select(Environment).order_by(Environment.name)))
    env_counts = Counter(a.environment.name for a in accounts if a.environment)
    by_conn = Counter(a.connection_id for a in accounts if a.status != "closed")
    last_ok, last_failed = _last_runs(db)

    missing: list[str] = []
    if not conns:
        missing.append("no_connection: no AWS connection is registered")
    if any(c.status == "error" for c in conns):
        missing.append("connection_error: a connection failed verification")
    if conns and not accounts:
        missing.append("no_accounts: discovery has not found accounts yet")
    if not envs:
        missing.append("no_environments: no environments (e.g. prod, nonprod) are defined")
    unclassified = [a for a in accounts if a.environment_id is None]
    if accounts and unclassified:
        missing.append(f"unclassified_accounts: {len(unclassified)} account(s) have no "
                       "environment")
    never = [a for a in accounts if a.last_snapshot_at is None and a.status == "active"]
    if never:
        missing.append(f"no_snapshot: {len(never)} account(s) have no IAM snapshot yet")
    unreachable = [a for a in accounts if a.status == "unreachable"]
    if unreachable:
        missing.append(f"unreachable_accounts: {len(unreachable)} account(s) could not be "
                       "assumed into (RoleManagerRead missing or wrong trust)")

    data = {
        "connections": [{"name": c.name, "type": c.type, "status": c.status,
                         "management_account_id": c.management_account_id,
                         "last_verified_at": iso(c.last_verified_at),
                         "last_error": (c.last_error or None) and c.last_error[:300],
                         "account_count": by_conn.get(c.id, 0)} for c in conns],
        "accounts": {"total": len(accounts),
                     "by_status": dict(sorted(Counter(a.status for a in accounts).items())),
                     "unclassified": len(unclassified),
                     "unreachable": [account_brief(a) for a in unreachable[:10]]},
        "environments": [{"name": e.name, "risk_level": e.risk_level,
                          "account_count": env_counts.get(e.name, 0)} for e in envs],
        "last_successful_snapshot_at": iso(last_ok.finished_at) if last_ok else None,
        "last_failed_snapshot": ({"at": iso(last_failed.started_at),
                                  "error": (last_failed.error or "")[:300]}
                                 if last_failed else None),
        "missing": missing,
    }
    summary = (f"{plural(len(conns), 'connection')}, {plural(len(accounts), 'account')}"
               + (f", {len(missing)} to fix" if missing else ", setup complete"))
    return result(data, summary=summary, meta={"setup_complete": not missing})


# --- get_setup_guide ---------------------------------------------------------------------

GuideKind = Literal["overview", "aws_account", "aws_org"]


class SetupGuideInput(_Input):
    kind: GuideKind = Field(
        default="overview",
        description="overview: what is needed and how it fits together; aws_org: connect a "
                    "whole AWS Organization; aws_account: connect one standalone account.")


def setup_guide(ctx: TurnContext, db: Session, args: SetupGuideInput) -> ToolOutput:
    path = GUIDES_DIR / f"{args.kind}.md"
    if not path.is_file():
        return error("guide_not_found", f"No guide named '{args.kind}'.")
    text = path.read_text(encoding="utf-8")
    return result({"kind": args.kind, "markdown": text}, untrusted=False,
                  summary=f"{args.kind} guide", limit=12000)


# --- list_accounts -----------------------------------------------------------------------

class ListAccountsInput(_Input):
    environment: str | None = Field(default=None, max_length=32,
                                    description="Only accounts in this environment "
                                                "('unclassified' for none).")
    connection: str | None = Field(default=None, max_length=63,
                                   description="Only accounts of this connection (by name).")


def list_accounts(ctx: TurnContext, db: Session, args: ListAccountsInput) -> ToolOutput:
    stmt = select(Account).order_by(Account.name).limit(201)
    if args.environment == "unclassified":
        stmt = stmt.where(Account.environment_id.is_(None))
    elif args.environment:
        env = db.scalar(select(Environment).where(Environment.name == args.environment))
        if env is None:
            names = list(db.scalars(select(Environment.name).order_by(Environment.name)))
            return error("unknown_environment", f"No environment named '{args.environment}'.",
                         environments=names)
        stmt = stmt.where(Account.environment_id == env.id)
    if args.connection:
        conn = db.scalar(select(Connection).where(Connection.name == args.connection))
        if conn is None:
            return error("connection_not_found", f"No connection named '{args.connection}'.")
        stmt = stmt.where(Account.connection_id == conn.id)
    rows = list(db.scalars(stmt))
    more = len(rows) > 200
    items = [{**account_brief(a), "status": a.status, "connection": a.connection.name,
              "is_management": a.is_management, "ou_path": a.ou_path,
              "environment_source": a.environment_source, "tags": a.tags or {}}
             for a in rows[:200]]
    return result({"accounts": items}, list_key="accounts", truncated=more,
                  summary=plural(len(items), "account"))


# --- refresh_account ---------------------------------------------------------------------

class RefreshAccountInput(_Input):
    account: str = Field(min_length=1, max_length=128,
                         description="Account name, 12-digit AWS account id, or rolemgr id.")


def refresh_account(ctx: TurnContext, db: Session, args: RefreshAccountInput) -> ToolOutput:
    account = resolve_account(db, args.account)
    if account.connection.status == "disabled":
        return error("connection_disabled",
                     f"The connection '{account.connection.name}' is disabled.")
    job_id = request_refresh(db, ctx.user, account.id)  # audits account.refresh_requested
    return result({"account": account_brief(account), "job_id": str(job_id),
                   "message": "Snapshot refresh queued. It usually finishes within a minute or "
                              "two; check list_accounts or get_setup_status for the new "
                              "snapshot_at."},
                  summary=f"refresh queued for {account.name}")


# --- request_connection_credentials ------------------------------------------------------

class CredentialsRequestInput(_Input):
    connection_name: str = Field(pattern=CONNECTION_NAME_PATTERN,
                                 description="Name for the new connection, e.g. 'example-org' "
                                             "(lowercase letters, digits, dashes).")
    connection_type: Literal["aws_org", "aws_account"] = Field(
        description="aws_org: the key belongs to the broker in the Organization management "
                    "account. aws_account: a single standalone account.")


def request_credentials(ctx: TurnContext, db: Session,
                        args: CredentialsRequestInput) -> ToolOutput:
    taken = db.scalar(select(func.count(Connection.id)).where(
        Connection.name == args.connection_name))
    if taken:
        return error("connection_name_taken",
                     f"A connection named '{args.connection_name}' already exists; pick "
                     "another name or use the existing connection.")
    request_id = str(uuid.uuid4())
    record(db, actor=ctx.user, action="chat.credentials_requested",
           target_type="chat_session", target_id=str(ctx.session_id),
           details={"connection_name": args.connection_name,
                    "connection_type": args.connection_type, "request_id": request_id,
                    "turn_id": str(ctx.turn_id)})
    db.commit()
    message = (f"Enter the access key of the rolemgr-broker IAM user for connection "
               f"'{args.connection_name}' ({args.connection_type}). The secret is sent "
               "directly to rolemgr and is never shown to the assistant.")
    event = {"request_id": request_id, "provider": "aws",
             "connection_name": args.connection_name,
             "connection_type": args.connection_type, "message": message}
    content = result(
        {"request_id": request_id, "status": "secure_prompt_shown",
         "instructions": "A secure prompt for the access key was shown in the operator's own "
                         "terminal. You will not see the key. Stop here and wait: the outcome "
                         "arrives as a connection_result system event in the next turn."},
        untrusted=False, summary="secure credentials prompt shown")
    content.events = [(EVENT_CREDENTIALS_REQUEST, event)]
    content.awaiting_input = True
    return content


TOOLS = [
    Tool("get_setup_status",
         "Show what is configured in rolemgr and what is missing: AWS connections, accounts, "
         "environments, and when the IAM snapshot last ran. Use it first for any setup "
         "question.",
         SetupStatusInput, caps.INVENTORY_READ, lambda a: "Checking the setup status",
         setup_status),
    Tool("get_setup_guide",
         "Get a step-by-step Markdown guide for connecting AWS to rolemgr (CloudFormation "
         "templates, the broker user, the member roles). kind=overview|aws_org|aws_account.",
         SetupGuideInput, caps.INVENTORY_READ, lambda a: f"Reading the {a.kind} setup guide",
         setup_guide),
    Tool("list_accounts",
         "List the AWS accounts rolemgr knows, with environment, risk level, status and the "
         "time of their last IAM snapshot. Optional filters: environment, connection.",
         ListAccountsInput, caps.INVENTORY_READ, lambda a: "Listing accounts", list_accounts),
]

REFRESH_TOOL = Tool(
    "refresh_account",
    "Queue a fresh IAM snapshot of one account (by name, 12-digit account id or rolemgr id). "
    "Use it when the data is stale or right after a connection was added.",
    RefreshAccountInput, caps.INVENTORY_REFRESH,
    lambda a: f"Queueing a snapshot refresh of {a.account}", refresh_account)

CREDENTIALS_TOOL = Tool(
    "request_connection_credentials",
    "Open a secure prompt in the operator's terminal to register a new AWS connection with "
    "the broker user's access key. You never see the key. Call it only after the "
    "CloudFormation steps are done; then stop and wait for the connection_result event.",
    CredentialsRequestInput, caps.CONNECTION_MANAGE,
    lambda a: f"Asking for the credentials of '{a.connection_name}'", request_credentials)
