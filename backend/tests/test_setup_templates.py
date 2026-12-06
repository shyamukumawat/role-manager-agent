"""GET /setup/templates[/{name}]."""

import pytest

from src.config import get_settings
from src.setup.service import parse_description

API = "/api/v1/setup/templates"

BROKER = """AWSTemplateFormatVersion: "2010-09-09"
Description: >-
  rolemgr broker identity. Deploy ONCE,
  in the management account.

Parameters:
  Foo:
    Description: not this one
"""


@pytest.fixture
def templates(tmp_path, monkeypatch):
    tdir = tmp_path / "templates"
    tdir.mkdir()
    (tdir / "rolemgr-broker.yaml").write_text(BROKER)
    (tdir / "plain.yaml").write_text("Description: 'Simple one'\nResources: {}\n")
    (tdir / "no-desc.yaml").write_text("Resources: {}\n")
    (tdir / "Upper.yaml").write_text("Description: hidden\n")  # name not allowed
    (tdir / "notes.txt").write_text("nope")
    (tdir / "sub").mkdir()
    (tmp_path / "secret.yaml").write_text("Description: outside\n")
    monkeypatch.setenv("ROLEMGR_SETUP_TEMPLATES_DIR", str(tdir))
    get_settings.cache_clear()
    return tdir


def test_list_templates(client, login_as, templates):
    login_as("viewer")
    r = client.get(API)
    assert r.status_code == 200
    items = r.json()["items"]
    assert [i["name"] for i in items] == ["no-desc.yaml", "plain.yaml", "rolemgr-broker.yaml"]
    by_name = {i["name"]: i for i in items}
    assert by_name["rolemgr-broker.yaml"]["description"] == (
        "rolemgr broker identity. Deploy ONCE, in the management account.")
    assert by_name["rolemgr-broker.yaml"]["size"] == len(BROKER.encode())
    assert by_name["plain.yaml"]["description"] == "Simple one"
    assert by_name["no-desc.yaml"]["description"] is None


def test_get_template(client, login_as, templates):
    login_as("viewer")
    r = client.get(f"{API}/rolemgr-broker.yaml")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/yaml")
    assert r.text == BROKER


@pytest.mark.parametrize("name", [
    "missing.yaml",
    "Upper.yaml",
    "notes.txt",
    "sub",
    "../secret.yaml",
    "..%2Fsecret.yaml",
    "%2Fetc%2Fpasswd",
    "/etc/passwd",
    "sub%2F..%2Fplain.yaml",  # (a literal "sub/../" is normalized away by the client)
    "plain.yaml.bak",
])
def test_bad_names_are_404(client, login_as, templates, name):
    login_as("viewer")
    r = client.get(f"{API}/{name}")
    assert r.status_code == 404, name
    # A literal "../" is resolved by the HTTP client before sending, so no route matches.
    expected = "not_found" if name.startswith("../") else "template_not_found"
    assert r.json()["error"]["code"] == expected


def test_symlink_out_of_dir_is_404(client, login_as, templates, tmp_path):
    login_as("viewer")
    (templates / "link.yaml").symlink_to(tmp_path / "secret.yaml")
    assert client.get(f"{API}/link.yaml").status_code == 404
    assert "link.yaml" not in [i["name"] for i in client.get(API).json()["items"]]


def test_missing_dir_lists_nothing(client, login_as, tmp_path, monkeypatch):
    monkeypatch.setenv("ROLEMGR_SETUP_TEMPLATES_DIR", str(tmp_path / "nope"))
    get_settings.cache_clear()
    login_as("viewer")
    assert client.get(API).json() == {"items": []}


def test_requires_auth(client, templates):
    assert client.get(API).status_code == 401


def test_shipped_templates_have_descriptions():
    from src.setup.service import list_templates

    get_settings.cache_clear()
    items = list_templates()
    assert {"rolemgr-broker.yaml", "rolemgr-member-roles.yaml"} <= {i.name for i in items}
    assert all(i.description for i in items)


@pytest.mark.parametrize("text,expected", [
    ('Description: "quoted"\n', "quoted"),
    ("Description: |\n  line one\n  line two\nResources: {}\n", "line one\nline two"),
    ("Description: >\n  a\n  b\n\n", "a b"),
    ("  Description: nested only\n", None),
])
def test_parse_description(text, expected):
    assert parse_description(text) == expected
