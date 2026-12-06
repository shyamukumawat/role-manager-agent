"""``rolemgr setup templates`` and ``rolemgr usage``."""

from __future__ import annotations

import json

import httpx

from rolemgr_cli.chat import credentials

BROKER = "AWSTemplateFormatVersion: '2010-09-09'\nResources: {}\n"
READ_ROLE = "AWSTemplateFormatVersion: '2010-09-09'\nDescription: read role\n"
TEMPLATES = {
    "items": [
        {"name": "rolemgr-read-role.yaml", "size": 812, "description": "Read role (StackSet)"},
        {"name": "rolemgr-broker.yaml", "size": 2048, "description": "Broker user and roles"},
    ]
}


def _mock_templates(api):
    api.get("/setup/templates").mock(return_value=httpx.Response(200, json=TEMPLATES))
    api.get("/setup/templates/rolemgr-broker.yaml").mock(
        return_value=httpx.Response(
            200, headers={"content-type": "application/yaml"}, content=BROKER.encode()
        )
    )
    api.get("/setup/templates/rolemgr-read-role.yaml").mock(
        return_value=httpx.Response(
            200, headers={"content-type": "application/yaml"}, content=READ_ROLE.encode()
        )
    )


def test_setup_templates_downloads_all(run, api, logged_in, tmp_path):
    _mock_templates(api)
    dest = tmp_path / "tpl"
    result = run("setup", "templates", "--out", str(dest))
    assert result.exit_code == 0, result.output
    assert (dest / "rolemgr-broker.yaml").read_text() == BROKER
    assert (dest / "rolemgr-read-role.yaml").read_text() == READ_ROLE
    out = result.stdout
    assert "rolemgr-broker.yaml" in out and "Broker user and roles" in out and "2.0 KB" in out
    assert "Downloaded 2 templates" in out
    assert "CloudFormation" in out and str(dest / "rolemgr-broker.yaml") in out


def test_setup_templates_default_dir(run, api, logged_in, tmp_path, monkeypatch):
    _mock_templates(api)
    monkeypatch.chdir(tmp_path)
    result = run("setup", "templates")
    assert result.exit_code == 0, result.output
    assert (tmp_path / "rolemgr-templates" / "rolemgr-broker.yaml").exists()


def test_setup_templates_json(run, api, logged_in, tmp_path):
    _mock_templates(api)
    result = run("--json", "setup", "templates", "--out", str(tmp_path))
    data = json.loads(result.stdout)
    assert data["items"] == TEMPLATES["items"]
    assert len(data["files"]) == 2


def test_setup_templates_rejects_unsafe_names(run, api, logged_in, tmp_path):
    api.get("/setup/templates").mock(
        return_value=httpx.Response(200, json={"items": [{"name": "../evil.yaml"}]})
    )
    result = run("setup", "templates", "--out", str(tmp_path / "t"))
    assert result.exit_code == 1
    assert "invalid template name" in result.stderr
    assert not (tmp_path / "evil.yaml").exists()


def test_setup_templates_errors(run, api, make, logged_in, tmp_path):
    api.get("/setup/templates").mock(return_value=httpx.Response(200, json=TEMPLATES))
    api.get("/setup/templates/rolemgr-read-role.yaml").mock(
        return_value=httpx.Response(404, json=make.error("template_not_found", "No such file"))
    )
    result = run("setup", "templates", "--out", str(tmp_path))
    assert result.exit_code == 1
    assert "No such file" in result.stderr and "template_not_found" in result.stderr


def test_setup_templates_empty(run, api, logged_in, tmp_path):
    api.get("/setup/templates").mock(return_value=httpx.Response(200, json={"items": []}))
    result = run("setup", "templates", "--out", str(tmp_path / "x"))
    assert result.exit_code == 0
    assert "no setup templates" in result.stdout


USAGE = {
    "person_id": "0193a5b0-0000-7000-8000-000000000001",
    "budget": {"daily_tokens": 2000000, "used_today": 12345, "resets_at": "2026-12-07T00:00:00Z"},
    "days": [
        {
            "date": "2026-12-05",
            "input_tokens": 3000,
            "output_tokens": 500,
            "cache_read_tokens": 9000,
            "llm_calls": 6,
        },
        {
            "date": "2026-12-06",
            "input_tokens": 1000,
            "output_tokens": 200,
            "cache_read_tokens": 5000,
            "llm_calls": 4,
        },
    ],
}


def test_usage(run, api, logged_in):
    route = api.get("/usage").mock(return_value=httpx.Response(200, json=USAGE))
    result = run("usage", "--days", "2")
    assert result.exit_code == 0, result.output
    assert route.calls.last.request.url.params["days"] == "2"
    out = result.stdout
    assert "12,345 of 2,000,000 tokens" in out and "(0.6%)" in out
    assert "2026-12-07 00:00 UTC" in out
    assert "2026-12-05" in out and "3,500" in out and "9,000" in out
    assert "Total" in out and "4,700" in out


def test_usage_no_budget_and_default_days(run, api, logged_in):
    data = USAGE | {"budget": {"daily_tokens": 0, "used_today": 50, "resets_at": None}, "days": []}
    route = api.get("/usage").mock(return_value=httpx.Response(200, json=data))
    result = run("usage")
    assert result.exit_code == 0, result.output
    assert route.calls.last.request.url.params["days"] == "7"
    assert "no daily budget" in result.stdout
    assert "No usage" in result.stdout


def test_usage_json_and_person(run, api, make, logged_in):
    pid = "0193a5b0-0000-7000-8000-000000000002"
    api.get(f"/people/{pid}").mock(return_value=httpx.Response(200, json=make.person(id=pid)))
    route = api.get("/usage").mock(return_value=httpx.Response(200, json=USAGE))
    result = run("--json", "usage", "--person", pid)
    assert json.loads(result.stdout) == USAGE
    assert route.calls.last.request.url.params["person_id"] == pid


def test_usage_days_range(run, logged_in):
    assert run("usage", "--days", "91").exit_code == 2


def test_usage_forbidden(run, api, make, logged_in):
    api.get("/usage").mock(
        return_value=httpx.Response(
            403,
            json=make.error(
                "insufficient_permissions", "Not allowed", {"required": "audit.read_all"}
            ),
        )
    )
    result = run("usage")
    assert result.exit_code == 1
    assert "audit.read_all" in result.stderr


def test_hidden_prompt_hides_input(monkeypatch):
    seen = {}

    def fake_prompt(label, **kw):
        seen.update(kw)
        return "x"

    monkeypatch.setattr(credentials.typer, "prompt", fake_prompt)
    credentials.prompt_hidden("Secret")
    assert seen.get("hide_input") is True
