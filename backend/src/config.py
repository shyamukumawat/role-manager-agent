"""Application settings, read from environment variables prefixed with ROLEMGR_ (or a .env file)."""

from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# repo root in dev (…/backend/src/config.py -> …), /app in the Docker image
_ROOT = Path(__file__).resolve().parents[2]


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

    # LLM / agent (Phase 2)
    llm_provider: str = "anthropic"  # anthropic | fake (tests)
    llm_model: str = "claude-opus-5-5"
    llm_effort: str = "medium"  # low | medium | high | xhigh | max
    llm_max_tokens: int = 16000
    llm_thinking_display: str = "summarized"  # summarized | omitted
    llm_server_fallbacks: bool = True  # Claude API: fallbacks="default" on refusals
    # Read from ROLEMGR_ANTHROPIC_API_KEY or plain ANTHROPIC_API_KEY. Never logged or returned.
    anthropic_api_key: str = Field(
        default="", validation_alias=AliasChoices("ROLEMGR_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY")
    )

    # Chat limits
    chat_max_steps: int = 15  # LLM calls per turn
    chat_max_turns_per_session: int = 50
    chat_daily_token_budget: int = 2_000_000  # input+output tokens per person per UTC day; 0 = off
    chat_turn_workers: int = 4  # concurrent turns per API process

    # CloudFormation templates served by GET /setup/templates/{name}
    setup_templates_dir: Path = _ROOT / "infra" / "aws"


@lru_cache
def get_settings() -> Settings:
    return Settings()
