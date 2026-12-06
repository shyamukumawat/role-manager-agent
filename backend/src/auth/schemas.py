from typing import Literal

from pydantic import BaseModel, Field

from src.people.schemas import PersonOut


class LoginIn(BaseModel):
    # Plain string on purpose: a malformed email is just another invalid credential.
    email: str = Field(max_length=320)
    password: str = Field(max_length=1024)
    client: Literal["cli", "web", "mobile"] = "cli"


class RefreshIn(BaseModel):
    refresh_token: str = Field(max_length=512)


class LogoutIn(BaseModel):
    refresh_token: str = Field(max_length=512)


class ChangePasswordIn(BaseModel):
    current_password: str = Field(max_length=1024)
    new_password: str = Field(max_length=1024)


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"  # noqa: S105 - OAuth token type, not a secret
    expires_in: int
    must_change_password: bool
    person: PersonOut


class MeOut(PersonOut):
    capabilities: list[str]
