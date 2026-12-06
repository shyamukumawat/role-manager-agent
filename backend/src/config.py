"""Application settings, read from environment variables prefixed with ROLEMGR_ (or a .env file)."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ROLEMGR_", env_file=".env", extra="ignore")

    environment: str = "dev"  # dev | test | prod

    # Database. SQLite is for local dev/tests only; Postgres in Docker/prod.
    database_url: str = "sqlite:///./rolemgr.db"

    # Auth
    jwt_secret: str = "change-me-in-production-please-32b+"  # noqa: S105 - overridden via env
    jwt_algorithm: str = "HS256"
    access_token_ttl_minutes: int = 15
    refresh_token_ttl_days: int = 7
    login_max_failures: int = 5
    login_lockout_minutes: int = 15
    login_rate_limit_per_minute: int = 5
    min_password_length: int = 12

    # Encryption of connection secrets: base64 of 32 random bytes.
    # Generate: python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
    master_key: str = ""
    master_key_version: int = 1

    # AWS
    aws_region: str = "us-east-1"
    aws_endpoint_url: str | None = None  # set to the moto server URL for local testing
    assume_role_session_seconds: int = 3600

    # Background work
    snapshot_interval_minutes: int = 30
    worker_poll_seconds: float = 2.0

    # Plans (Phase 3)
    plan_expiry_hours: int = 24


@lru_cache
def get_settings() -> Settings:
    return Settings()
