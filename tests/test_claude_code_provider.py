#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "pytest==9.1.1",
#     "pytest-xdist==3.8.0",
#     "click==8.3.3",
#     "curl_cffi==0.13.0",
#     "pycryptodome==3.23.0",
#     "mcp==2.2.0",
#     "websockets==17.2",
#     "starlette==1.8.0",
#     "uvicorn==0.54.0",
#     "sqlalchemy==2.1.4",
#     "pydantic==2.12.5",
#     "httpx==0.28.1",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""Claude Code cloud sessions share Cowork's session API; only the cowork-remote tag separates them."""

import importlib.machinery
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

from click.testing import CliRunner
import pytest

from one_conv import cloud_cli, cloud_send, namespaces
from one_conv.cloud import synchronize
from one_conv.providers.base import ProviderAccount, SchemaChanged
from one_conv.providers.cowork import ClaudeCodeProvider, CoworkProvider

SESSION = "cse_011Test"
COWORK_SESSION = "cse_011Cowork"
ACCOUNT = ProviderAccount("account", "Work", ("claude_code:list",))


@pytest.fixture
def event():
    return {"event_id": "event-1", "sequence_num": "1", "event_type": "user",
            "created_at": "2026-12-11T00:00:00Z",
            "payload": {"message": {"role": "user", "content": "Fix the flaky test"}}}


@pytest.fixture
def rows():
    return [{"id": SESSION, "title": "Code task", "updated_at": "2026-12-11T00:00:00Z",
             "tags": ["config:agent-config-recorded", "config:auto-create-pr:ready"]},
            {"id": "cse_011Untagged", "title": "Untagged", "tags": []},
            {"id": "cse_011Remote", "title": "Remote Control", "tags": ["remote-control-sdk"]},
            {"id": COWORK_SESSION, "title": "Cowork task", "tags": ["cowork-remote"]}]


@pytest.fixture
def requests():
    return []


@pytest.fixture
def transport(rows, event, requests):
    details = {row["id"]: row for row in rows}

    def get(path, params=None):
        requests.append((path, params))
        if path == "/v1/code/sessions":
            return {"data": rows}
        if path.endswith("/events"):
            return {"data": [event]}
        return {"response_shape": details[path.rsplit("/", 1)[1]]}
    return SimpleNamespace(get=get)


@pytest.fixture
def provider(transport):
    stub = ClaudeCodeProvider(SimpleNamespace(headers={}), "org", authenticated_account=ACCOUNT)
    stub.transport = transport
    stub.identity = SimpleNamespace(validate_connection=lambda: ACCOUNT)
    return stub


@pytest.mark.parametrize("identifier", [SESSION, "cse_011Untagged", "cse_011Remote"])
def test_listing_keeps_non_cowork_sessions(provider, identifier):
    assert identifier in [item.id for item in provider.list_conversations().items]


def test_listing_drops_cowork_sessions(provider):
    assert COWORK_SESSION not in [item.id for item in provider.list_conversations().items]


def test_listing_requests_every_code_session(provider, requests):
    provider.list_conversations()
    assert requests == [("/v1/code/sessions", {"limit": 50})]


def test_listing_tolerates_missing_tags(provider, rows):
    rows.append({"id": "cse_011NoTags", "title": "No tags"})
    assert "cse_011NoTags" in [item.id for item in provider.list_conversations().items]


def test_session_url_is_claude_code(provider):
    assert provider.list_conversations().items[0].source_url == f"https://claude.ai/code/{SESSION}"


def test_reads_session_events(provider):
    assert provider.read_conversation(SESSION).messages[0].text == "Fix the flaky test"


def test_read_refuses_cowork_session(provider):
    with pytest.raises(SchemaChanged, match="Claude Code session identity or product mismatch"):
        provider.read_conversation(COWORK_SESSION)


def test_cowork_still_rejects_a_claude_code_row(transport):
    stub = CoworkProvider(SimpleNamespace(headers={}), "org", authenticated_account=ACCOUNT)
    stub.transport = transport
    with pytest.raises(SchemaChanged, match="Cowork listing returned a different session product"):
        stub.list_conversations()


def test_cache_document_is_claude_code_source(provider, tmp_path):
    synchronize(provider, "claude-code-cloud", root=tmp_path)
    document = next(path for path in tmp_path.glob("*/*.json") if path.name != ".status.json")
    assert json.loads(document.read_text())["source"] == "claude-code-cloud"


def test_namespace_maps_to_product():
    assert namespaces.CLOUD_PRODUCTS["claude-code"] == "claude-code-cloud"


def test_product_uses_claude_logins():
    assert "claude-code-cloud" in namespaces.CLAUDE_PRODUCTS


def test_cloud_cli_supports_product():
    assert "claude-code-cloud" in cloud_cli.PRODUCTS


def test_browser_provider_builds_claude_code_provider():
    accounts = [{"account_id": "work", "organization_id": "org", "organization_label": "Work",
                 "session": SimpleNamespace(headers={}, cookies={})}]
    provider = cloud_cli.browser_provider("claude-code-cloud", "Work", lambda: iter(accounts))
    assert type(provider) is ClaudeCodeProvider


def test_send_address_resolves_product():
    assert cloud_send.split_target("claude-code:cse_011") == ("claude-code-cloud", "cse_011")


@pytest.fixture
def saved_session(tmp_path, monkeypatch):
    (tmp_path / "account").mkdir()
    (tmp_path / "account" / "s.json").write_text(json.dumps({
        "source": "claude-code-cloud", "id": SESSION, "session": "abc", "title": "Code task",
        "account_id": "acct", "account_label": "Work"}))
    monkeypatch.setattr(cloud_send, "cache_root", lambda: tmp_path)

    class Provider:
        def send_message(self, conversation_id, text, **options):
            return SimpleNamespace(message_id="posted", reply_id=None, reply="done", stop_reason="success")
    monkeypatch.setattr(cloud_cli, "browser_provider", lambda product, account, discover: Provider())


def test_deliver_returns_claude_code_url(saved_session):
    receipt = cloud_send.deliver("claude-code-cloud", "Code task", "hi", accounts=lambda: iter(()))
    assert receipt["url"] == f"https://claude.ai/code/{SESSION}"


def test_deliver_addresses_the_session(saved_session):
    receipt = cloud_send.deliver("claude-code-cloud", "Code task", "hi", accounts=lambda: iter(()))
    assert receipt["to"] == "claude-code:" + SESSION


@pytest.fixture
def app(monkeypatch):
    loader = importlib.machinery.SourceFileLoader("claude_code_cli", str(Path(__file__).parents[1] / "one_conv_cli.py"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, loader.name, module)
    loader.exec_module(module)
    return module


@pytest.mark.parametrize("command", ["chats", "read", "pull", "accounts", "connect", "send"])
def test_namespace_exposes_command(app, command):
    assert CliRunner().invoke(app.cli, ["cloud", "claude-code", command, "-h"]).exit_code == 0


def test_providers_lists_claude_code(app):
    result = CliRunner().invoke(app.cli, ["cloud", "providers"])
    assert "claude-code-cloud" in [row["product"] for row in json.loads(result.stdout)]


def test_readers_discover_only_claude_code(app, monkeypatch):
    seen = []
    monkeypatch.setattr(app, "_load_read_state", lambda: {})
    monkeypatch.setattr(app, "_iter_all_projects", lambda sources: seen.append(sources) or iter(()))
    CliRunner().invoke(app.cli, ["cloud", "claude-code", "chats", "--json"])
    assert seen == [("claude-code-cloud",)]
