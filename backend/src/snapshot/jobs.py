"""Job handlers of the snapshot module. Imported by src/worker.py (and the API modules)."""

import uuid
from typing import Any

from sqlalchemy.orm import Session

from src.jobs.service import handler
from src.snapshot.service import snapshot_account

SNAPSHOT_JOB = "snapshot.account"


@handler(SNAPSHOT_JOB)
def run_snapshot(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """payload {"account_id", "trigger"?} -> {"principals", "policies", "access_keys"}"""
    return snapshot_account(
        db, uuid.UUID(str(payload["account_id"])), payload.get("trigger", "schedule")
    )
