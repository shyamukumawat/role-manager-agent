"""Job handlers of the inventory module. Imported by src/worker.py (and the API modules)."""

import uuid
from typing import Any

from sqlalchemy.orm import Session

from src.inventory.service import discover_accounts
from src.jobs.service import handler

DISCOVER_JOB = "inventory.discover"


@handler(DISCOVER_JOB)
def run_discovery(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """payload {"connection_id"} -> {"accounts_found", "accounts_new", "snapshots_queued"}"""
    return discover_accounts(db, uuid.UUID(str(payload["connection_id"])))
