import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from src.common.time import as_utc

# SQLite hands back naive datetimes; the contract wants ISO-8601 with a timezone.
UtcDateTime = Annotated[datetime, AfterValidator(as_utc)]

NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{1,62}$"
ROLE_NAME_PATTERN = r"^[\w+=,.@-]{1,64}$"
REGION_PATTERN = r"^[a-z]{2}(-[a-z]+)+-\d$"


class AccessKeyCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access_key_id: str = Field(min_length=16, max_length=128, pattern=r"^[A-Z0-9]+$")
    secret_access_key: str = Field(min_length=1, max_length=256, repr=False)


class ConnectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["aws"] = "aws"
    name: str = Field(pattern=NAME_PATTERN)
    type: Literal["aws_org", "aws_account"]
    # A plain string so unsupported methods get the contract's specific error code.
    auth_method: str = "access_key"
    credentials: AccessKeyCredentials | None = None
    read_role_name: str = Field(default="RoleManagerRead", pattern=ROLE_NAME_PATTERN)
    write_role_name: str = Field(default="RoleManagerWrite", pattern=ROLE_NAME_PATTERN)
    region: str = Field(default="us-east-1", pattern=REGION_PATTERN)


class ConnectionPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["active", "disabled"] | None = None
    read_role_name: str | None = Field(default=None, pattern=ROLE_NAME_PATTERN)
    write_role_name: str | None = Field(default=None, pattern=ROLE_NAME_PATTERN)


class ConnectionOut(BaseModel):
    id: uuid.UUID
    provider: str
    name: str
    type: str
    auth_method: str
    management_account_id: str
    read_role_name: str
    write_role_name: str
    region: str
    status: str
    last_verified_at: UtcDateTime | None
    last_error: str | None
    key_hint: str | None
    account_count: int
    created_at: UtcDateTime
    created_by: uuid.UUID | None


class ConnectionList(BaseModel):
    items: list[ConnectionOut]
    next_cursor: str | None = None


class ConnectionCreated(BaseModel):
    connection: ConnectionOut
    discovery_job_id: uuid.UUID


class JobAccepted(BaseModel):
    job_id: uuid.UUID
