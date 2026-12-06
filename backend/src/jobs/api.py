import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from src.auth.deps import CurrentUser, require
from src.common import capabilities as caps
from src.common.errors import NotFound
from src.db.session import get_db
from src.jobs.models import Job

router = APIRouter(prefix="/jobs", tags=["jobs"])


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    type: str
    status: str
    attempts: int
    max_attempts: int
    last_error: str | None
    result: dict[str, Any] | None
    created_at: datetime
    finished_at: datetime | None


@router.get("/{job_id}", response_model=JobOut)
def get_job(
    job_id: uuid.UUID,
    _: CurrentUser = Depends(require(caps.JOBS_READ)),
    db: Session = Depends(get_db),
) -> JobOut:
    job = db.get(Job, job_id)
    if job is None:
        raise NotFound("Job not found", code="job_not_found")
    out = JobOut.model_validate(job)
    if out.last_error:  # don't leak tracebacks to clients
        out.last_error = out.last_error.splitlines()[0]
    return out
