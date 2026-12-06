"""GET /usage."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from src.chat.models import LlmUsage
from src.common.time import utcnow
from src.config import get_settings

API = "/api/v1/usage"


def _usage(person_id, created_at, inp=0, out=0, cache=0):
    return LlmUsage(person_id=person_id, provider="fake", model="m", input_tokens=inp,
                    output_tokens=out, cache_read_tokens=cache, created_at=created_at)


def test_own_usage(client, db, login_as):
    user = login_as("viewer")
    now = utcnow()
    today = datetime(now.year, now.month, now.day, tzinfo=UTC)
    db.add_all([
        _usage(user.id, today + timedelta(seconds=1), inp=1000, out=200, cache=5000),
        _usage(user.id, today + timedelta(seconds=2), inp=10, out=5),
        _usage(user.id, today - timedelta(hours=1), inp=7, out=3),  # yesterday
        _usage(user.id, today - timedelta(days=30), inp=999),  # outside the window
        _usage(uuid.uuid4(), now, inp=123456),  # someone else
    ])
    db.commit()

    r = client.get(API, params={"days": 7})
    assert r.status_code == 200
    body = r.json()
    assert body["person_id"] == str(user.id)
    budget = body["budget"]
    assert budget["daily_tokens"] == get_settings().chat_daily_token_budget
    assert budget["used_today"] == 1215  # cache reads don't count
    assert budget["resets_at"] == (today + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    days = body["days"]
    assert len(days) == 7
    assert days[-1] == {"date": today.date().isoformat(), "input_tokens": 1010,
                        "output_tokens": 205, "cache_read_tokens": 5000, "llm_calls": 2}
    assert days[-2]["date"] == (today - timedelta(days=1)).date().isoformat()
    assert days[-2]["llm_calls"] == 1 and days[-2]["input_tokens"] == 7
    assert sum(d["llm_calls"] for d in days) == 3


def test_days_bounds(client, login_as):
    login_as("viewer")
    assert len(client.get(API, params={"days": 1}).json()["days"]) == 1
    assert len(client.get(API, params={"days": 90}).json()["days"]) == 90
    assert len(client.get(API).json()["days"]) == 7
    for bad in (0, 91):
        r = client.get(API, params={"days": bad})
        assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"


def test_budget_off(client, login_as, monkeypatch):
    monkeypatch.setenv("ROLEMGR_CHAT_DAILY_TOKEN_BUDGET", "0")
    get_settings.cache_clear()
    login_as("viewer")
    assert client.get(API).json()["budget"]["daily_tokens"] == 0


@pytest.mark.parametrize("role", ["viewer", "admin"])
def test_other_person_needs_audit_read_all(client, login_as, role):
    login_as(role)
    r = client.get(API, params={"person_id": str(uuid.uuid4())})
    assert r.status_code == 403 and r.json()["error"]["code"] == "insufficient_permissions"


def test_super_admin_sees_other_person(client, db, login_as):
    other = uuid.uuid4()
    db.add(_usage(other, utcnow(), inp=40, out=2))
    db.commit()
    me = login_as("super_admin")
    body = client.get(API, params={"person_id": str(other)}).json()
    assert body["person_id"] == str(other) and body["budget"]["used_today"] == 42
    # own id via person_id is always fine
    login_as("viewer", id=me.id)
    assert client.get(API, params={"person_id": str(me.id)}).status_code == 200


def test_usage_requires_auth(client):
    assert client.get(API).status_code == 401
