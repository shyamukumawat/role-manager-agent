"""Environments, environment rules and accounts. One module, three resource prefixes."""

import uuid

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from src.auth.deps import CurrentUser, require
from src.common import capabilities as caps
from src.connections.schemas import JobAccepted
from src.db.session import get_db
from src.inventory import jobs as _inventory_jobs  # noqa: F401 - registers job handlers
from src.inventory import service
from src.inventory.schemas import (
    AccountList,
    AccountOut,
    AccountPatch,
    EnvironmentCreate,
    EnvironmentList,
    EnvironmentOut,
    EnvironmentPatch,
    RuleList,
    RulesPut,
    RulesReplaced,
)
from src.snapshot import jobs as _snapshot_jobs  # noqa: F401 - registers job handlers

environments = APIRouter(prefix="/environments", tags=["environments"])
rules = APIRouter(prefix="/environment-rules", tags=["environments"])
accounts = APIRouter(prefix="/accounts", tags=["accounts"])


# --- environments ------------------------------------------------------------------------

@environments.get("", response_model=EnvironmentList)
def list_environments(
    _: CurrentUser = Depends(require(caps.INVENTORY_READ)),
    db: Session = Depends(get_db),
) -> EnvironmentList:
    return EnvironmentList(items=service.list_environments(db), next_cursor=None)


@environments.post("", response_model=EnvironmentOut, status_code=status.HTTP_201_CREATED)
def create_environment(
    body: EnvironmentCreate,
    user: CurrentUser = Depends(require(caps.INVENTORY_MANAGE)),
    db: Session = Depends(get_db),
) -> EnvironmentOut:
    return service.create_environment(db, user, body)


@environments.patch("/{env_id}", response_model=EnvironmentOut)
def update_environment(
    env_id: uuid.UUID,
    body: EnvironmentPatch,
    user: CurrentUser = Depends(require(caps.INVENTORY_MANAGE)),
    db: Session = Depends(get_db),
) -> EnvironmentOut:
    return service.update_environment(db, user, env_id, body)


@environments.delete("/{env_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_environment(
    env_id: uuid.UUID,
    user: CurrentUser = Depends(require(caps.INVENTORY_MANAGE)),
    db: Session = Depends(get_db),
) -> Response:
    service.delete_environment(db, user, env_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- rules -------------------------------------------------------------------------------

@rules.get("", response_model=RuleList)
def list_rules(
    _: CurrentUser = Depends(require(caps.INVENTORY_READ)),
    db: Session = Depends(get_db),
) -> RuleList:
    return RuleList(items=[service.rule_out(r) for r in service.list_rules(db)])


@rules.put("", response_model=RulesReplaced)
def replace_rules(
    body: RulesPut,
    user: CurrentUser = Depends(require(caps.INVENTORY_MANAGE)),
    db: Session = Depends(get_db),
) -> RulesReplaced:
    saved, reclassified = service.replace_rules(db, user, body.rules)
    return RulesReplaced(items=[service.rule_out(r) for r in saved], next_cursor=None,
                         reclassified=reclassified)


# --- accounts ----------------------------------------------------------------------------

@accounts.get("", response_model=AccountList)
def list_accounts(
    connection_id: uuid.UUID | None = None,
    environment: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = None,
    _: CurrentUser = Depends(require(caps.INVENTORY_READ)),
    db: Session = Depends(get_db),
) -> AccountList:
    rows, next_cursor = service.list_accounts(
        db, connection_id=connection_id, environment=environment, limit=limit, cursor=cursor
    )
    return AccountList(items=[service.account_out(a) for a in rows], next_cursor=next_cursor)


@accounts.get("/{account_id}", response_model=AccountOut)
def get_account(
    account_id: uuid.UUID,
    _: CurrentUser = Depends(require(caps.INVENTORY_READ)),
    db: Session = Depends(get_db),
) -> AccountOut:
    return service.account_out(service.get_account(db, account_id))


@accounts.patch("/{account_id}", response_model=AccountOut)
def patch_account(
    account_id: uuid.UUID,
    body: AccountPatch,
    user: CurrentUser = Depends(require(caps.INVENTORY_MANAGE)),
    db: Session = Depends(get_db),
) -> AccountOut:
    account = service.set_account_environment(db, user, account_id, body.environment)
    return service.account_out(account)


@accounts.post("/{account_id}/refresh", response_model=JobAccepted,
               status_code=status.HTTP_202_ACCEPTED)
def refresh_account(
    account_id: uuid.UUID,
    user: CurrentUser = Depends(require(caps.INVENTORY_REFRESH)),
    db: Session = Depends(get_db),
) -> JobAccepted:
    return JobAccepted(job_id=service.request_refresh(db, user, account_id))


# Auto-mounted by src/main.py under /api/v1 (the registry looks for `router`).
router = APIRouter()
router.include_router(environments)
router.include_router(rules)
router.include_router(accounts)
