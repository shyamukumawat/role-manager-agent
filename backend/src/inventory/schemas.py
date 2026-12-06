import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.connections.schemas import UtcDateTime

RiskLevel = Literal["low", "medium", "high", "critical"]
MatchType = Literal["tag", "ou_path", "name_regex", "account_id"]
ENV_NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{0,31}$"


class EnvironmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    risk_level: str
    description: str | None
    account_count: int = 0
    created_at: UtcDateTime


class EnvironmentList(BaseModel):
    items: list[EnvironmentOut]
    next_cursor: str | None = None


class EnvironmentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=ENV_NAME_PATTERN)
    risk_level: RiskLevel
    description: str | None = Field(default=None, max_length=2000)


class EnvironmentPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, pattern=ENV_NAME_PATTERN)
    risk_level: RiskLevel | None = None
    description: str | None = Field(default=None, max_length=2000)


class RuleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    match_type: MatchType
    match_key: str | None = Field(default=None, max_length=128)
    match_value: str = Field(min_length=1, max_length=512)
    environment: str


class RulesPut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rules: list[RuleIn] = Field(max_length=500)


class RuleOut(BaseModel):
    id: uuid.UUID
    priority: int
    match_type: str
    match_key: str | None
    match_value: str
    environment_id: uuid.UUID
    environment_name: str


class RuleList(BaseModel):
    items: list[RuleOut]
    next_cursor: str | None = None


class RulesReplaced(RuleList):
    reclassified: int


class AccountOut(BaseModel):
    id: uuid.UUID
    connection_id: uuid.UUID
    connection_name: str
    external_id: str
    name: str
    email: str | None
    ou_path: str | None
    tags: dict[str, str]
    environment_id: uuid.UUID | None
    environment_name: str | None
    risk_level: str | None
    environment_source: str
    is_management: bool
    status: str
    last_discovered_at: UtcDateTime | None
    last_snapshot_at: UtcDateTime | None


class AccountList(BaseModel):
    items: list[AccountOut]
    next_cursor: str | None = None


class AccountPatch(BaseModel):
    """`{"environment": "prod"}` sets it manually; `{"environment": null}` returns to the rules."""

    model_config = ConfigDict(extra="forbid")

    environment: str | None
