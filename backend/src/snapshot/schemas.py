import uuid

from pydantic import BaseModel

from src.connections.schemas import UtcDateTime


class AccessKeyOut(BaseModel):
    access_key_id: str
    status: str
    aws_created_at: UtcDateTime | None
    last_used_at: UtcDateTime | None


class PrincipalOut(BaseModel):
    id: uuid.UUID
    arn: str
    name: str
    principal_type: str
    path: str
    tags: dict[str, str]
    permission_boundary_arn: str | None
    is_service_linked: bool
    aws_created_at: UtcDateTime | None
    last_used_at: UtcDateTime | None
    attached_policies: list[str]
    groups: list[str]
    access_keys: list[AccessKeyOut]


class PrincipalList(BaseModel):
    items: list[PrincipalOut]
    next_cursor: str | None = None
