import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from src.common.time import as_utc

UtcDateTime = Annotated[datetime, AfterValidator(as_utc)]

MAX_MESSAGE_CHARS = 8000


class ActiveTurn(BaseModel):
    id: uuid.UUID
    status: Literal["queued", "running", "awaiting_input"]


class SessionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    provider: str
    model: str
    status: str
    turn_count: int
    created_at: UtcDateTime
    last_message_at: UtcDateTime | None
    active_turn: ActiveTurn | None = None
    last_event_seq: int = 0


class SessionList(BaseModel):
    items: list[SessionOut]
    next_cursor: str | None = None


class SessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=120)


class SessionPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=120)
    status: Literal["active", "archived"] | None = None


class MessageOut(BaseModel):
    seq: int
    role: str
    turn_id: uuid.UUID | None
    created_at: UtcDateTime
    content: list[dict[str, Any]]


class MessageList(BaseModel):
    items: list[MessageOut]
    next_after_seq: int | None = None


class MessagePost(BaseModel):
    """Exactly one of `content` (text) or `event`. The event's kind/keys are validated by the
    agent's `build_user_message` (contract: 422 invalid_event)."""

    model_config = ConfigDict(extra="forbid")

    content: str | None = Field(default=None, max_length=MAX_MESSAGE_CHARS)
    event: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> "MessagePost":
        if (self.content is None) == (self.event is None):
            raise ValueError("Send exactly one of 'content' or 'event'")
        if self.content is not None and not self.content.strip():
            raise ValueError("'content' must not be empty")
        return self


class MessageAccepted(BaseModel):
    turn_id: uuid.UUID
    message_seq: int


class CancelAccepted(BaseModel):
    turn_id: uuid.UUID


class UsageBudget(BaseModel):
    daily_tokens: int
    used_today: int
    resets_at: UtcDateTime


class UsageDay(BaseModel):
    date: date
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    llm_calls: int = 0


class UsageOut(BaseModel):
    person_id: uuid.UUID
    budget: UsageBudget
    days: list[UsageDay]
