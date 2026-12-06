"""Shared test fixtures (owned by the lead; ask before changing).

Every test gets a fresh in-memory SQLite database with all models created.

    def test_something(client, db, login_as):
        login_as("super_admin")           # fake the caller (bypasses real auth)
        r = client.get("/api/v1/accounts")

backend-core's own auth tests should NOT use login_as; they exercise the real token flow.
"""

import base64
import os

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("ROLEMGR_ENVIRONMENT", "test")
os.environ.setdefault("ROLEMGR_DATABASE_URL", "sqlite://")
os.environ.setdefault("ROLEMGR_JWT_SECRET", "test-secret-test-secret-test-secret-123")
os.environ.setdefault("ROLEMGR_MASTER_KEY", base64.b64encode(b"k" * 32).decode())
os.environ.setdefault("ROLEMGR_AWS_REGION", "us-east-1")
# Fake AWS credentials so boto3 never touches real AWS (moto intercepts calls).
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
# Tests never call a real LLM.
os.environ["ROLEMGR_LLM_PROVIDER"] = "fake"
os.environ["ROLEMGR_ANTHROPIC_API_KEY"] = ""

from src.auth.deps import CurrentUser, current_user  # noqa: E402
from src.config import get_settings  # noqa: E402
from src.db import session as db_session  # noqa: E402
from src.db.base import Base  # noqa: E402
from src.db.registry import import_all_models  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_database():
    get_settings.cache_clear()
    engine = db_session.init_engine("sqlite://")
    import_all_models()
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def db():
    session = db_session.get_sessionmaker()()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def app():
    from src.main import create_app

    application = create_app()
    yield application
    application.dependency_overrides.clear()


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def login_as(app):
    """Override the caller. Returns the CurrentUser so tests can use its id/email."""

    def _login(role: str, email: str = "tester@example.com", **kw) -> CurrentUser:
        user = CurrentUser.for_role(role, email=email, **kw)
        app.dependency_overrides[current_user] = lambda: user
        return user

    return _login
