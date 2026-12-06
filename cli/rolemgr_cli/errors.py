"""Exceptions shared by the client and the commands."""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    """An error response from the server: ``{"error": {code, message, details}}``."""

    def __init__(
        self, status: int, code: str, message: str, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


class CliError(Exception):
    """A user-facing error raised by the CLI itself (bad input, name not found...)."""

    def __init__(self, message: str, *, exit_code: int = 1, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.hint = hint


class NotLoggedIn(CliError):
    """No usable session: not logged in, or the session ended. Exit code 2."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message, exit_code=2, hint=hint or "Run `rolemgr login` to sign in.")


class ConnectionLost(CliError):
    """A streaming connection could not be opened (the caller may retry)."""
