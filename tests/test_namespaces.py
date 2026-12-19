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
"""Namespace dispatch isolates history sources and preserves existing automation."""

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sqlite3
import sys

import click
from click.testing import CliRunner
import pytest

from one_conv import cloud_cli, namespaces, native_auth


@pytest.fixture
def app(monkeypatch):
    loader = importlib.machinery.SourceFileLoader("namespace_cli", str(Path(__file__).parents[1] / "one_conv_cli.py"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, loader.name, module)
    loader.exec_module(module)
    return module


def test_root_lists_only_namespaces(app):
    result = CliRunner().invoke(app.cli, ["--help"])
    commands = result.output.split("Commands:\n")[1].split("\n\n")[0]
    assert [line.strip().split()[0] for line in commands.splitlines()] == ["cloud", "local", "live", "board", "mcp", "update"]


def test_local_entry_retains_history_sync(app, monkeypatch):
    calls = []
    monkeypatch.setattr(app, "_archive_sync_in_background", lambda: calls.append("sync"))
    CliRunner().invoke(app.cli, ["local", "--help"])
    assert calls == ["sync"]


@pytest.fixture
def saved_conversations(app, monkeypatch, tmp_path):
    account = tmp_path / "account"
    account.mkdir()
    (account / "first.json").write_text(json.dumps({
        "source": "claude-chat", "session": "first", "cwd": "claude-chat:personal",
        "title": "First conversation", "turns": [{"role": "user", "text": "Hello", "ts": "2026-01-01T00:00:00Z"}],
    }))
    (account / "second.json").write_text(json.dumps({
        "source": "claude-chat", "session": "second", "cwd": "claude-chat:personal",
        "title": "Second conversation", "account_label": "personal@example.test",
        "turns": [{"role": "user", "text": "Hi", "ts": "2026-02-01T00:00:00Z"}],
    }))
    monkeypatch.setenv("ONE_CONV_CLOUD_CACHE", str(tmp_path))
    monkeypatch.setattr(app, "_chatgpt_iter_projects", lambda: iter(()))
    monkeypatch.setattr(app, "_claude_accounts", lambda: pytest.fail("Listing must stay offline"))
    monkeypatch.setattr(app, "_chatgpt_accounts", lambda: pytest.fail("Listing must stay offline"))
    os.utime(account / "first.json", (1900000000, 1900000000))
    return tmp_path


@pytest.mark.parametrize("path", [["cloud"], ["cloud", "claude"]])
def test_cloud_chats_lists_conversations_by_activity(app, saved_conversations, path):
    result = CliRunner().invoke(app.cli, [*path, "chats", "--json", "--limit", "0"])
    assert [row["uuid"] for row in json.loads(result.stdout)] == ["second", "first"]


def test_cloud_chats_limits_conversations(app, saved_conversations):
    result = CliRunner().invoke(app.cli, ["cloud", "chats", "--json", "--limit", "1"])
    assert [row["title"] for row in json.loads(result.stdout)] == ["Second conversation"]


def test_cached_accounts_preserves_group_counts(app, saved_conversations):
    result = CliRunner().invoke(app.cli, ["cloud", "cached-accounts", "--json"])
    assert [(row["cwd"], row["threads"]) for row in json.loads(result.stdout)] == [("claude-chat:personal", 2)]


def test_cloud_chats_human_output_has_titles(app, saved_conversations):
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "chats", "--limit", "1"])
    assert "Second conversation" in result.output


def test_cloud_chats_displays_account_label(app, saved_conversations):
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "chats", "--limit", "1"])
    assert "personal@example.test" in result.output


def test_cloud_chats_json_preserves_account_identity(app, saved_conversations):
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "chats", "--json", "--limit", "1"])
    assert json.loads(result.stdout)[0]["cwd"] == "claude-chat:personal"


def test_cloud_chats_explains_unread_marker(app, saved_conversations):
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "chats"])
    assert "Unread in one-conv" in result.output


def test_claude_does_not_inherit_openai_account_label(app, saved_conversations, monkeypatch):
    monkeypatch.setattr(app, "_chatgpt_cached_accounts", lambda: [{"account_id": "personal", "email": "openai@example.test"}])
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "chats", "--json"])
    assert json.loads(result.stdout)[1]["account_label"] == "personal"


def test_cloud_chats_process_lists_individual_conversations(saved_conversations):
    result = subprocess.run([sys.executable, "-O", str(Path(__file__).parents[1] / "one_conv_cli.py"),
                             "cloud", "claude", "chats", "--json"],
                            capture_output=True, text=True, check=True, timeout=10)
    assert [row["uuid"] for row in json.loads(result.stdout)] == ["second", "first"]


@pytest.mark.parametrize("path", [["cloud", "read"], ["cloud", "chat"], ["cloud", "thread"], ["cloud", "claude", "read"]])
def test_cloud_read_opens_displayed_id(app, saved_conversations, path):
    result = CliRunner().invoke(app.cli, [*path, "sec", "--json", "--no-mark-read"])
    assert json.loads(result.stdout)["turns"][0]["text"] == "Hi"


def test_cloud_read_matches_title(app, saved_conversations):
    result = CliRunner().invoke(app.cli, ["cloud", "read", "Second conversation", "--json", "--no-mark-read"])
    assert json.loads(result.stdout)["session"] == "second"


def test_cloud_read_rejects_ambiguous_title(app, saved_conversations):
    result = CliRunner().invoke(app.cli, ["cloud", "read", "conversation", "--no-mark-read"])
    assert "Several conversations match" in result.stderr


def test_cloud_read_refresh_is_available(app):
    result = CliRunner().invoke(app.cli, ["cloud", "read", "--help"])
    assert "--refresh" in result.stdout


def test_cloud_read_process_resolves_id(saved_conversations):
    result = subprocess.run([sys.executable, "-O", str(Path(__file__).parents[1] / "one_conv_cli.py"),
                             "cloud", "read", "sec", "--json", "--no-mark-read"],
                            capture_output=True, text=True, check=True, timeout=10)
    assert json.loads(result.stdout)["session"] == "second"


@pytest.fixture
def cloud_tool_history(saved_conversations):
    path = saved_conversations / "account" / "second.json"
    document = json.loads(path.read_text())
    document["turns"] = [
        {"role": "user", "text": "Question", "content_blocks": [{"type": "text", "text": "Question"}]},
        {"role": "assistant", "text": "[Thinking block retained in source content]", "content_blocks": [{"type": "thinking", "thinking": "internal-marker"}]},
        {"role": "assistant", "text": "[Tool call: Lookup]", "content_blocks": [{"type": "tool_use", "name": "Lookup", "input": {"query": "tool-marker"}}]},
        {"role": "user", "text": "[Tool result]", "content_blocks": [{"type": "tool_result", "content": "result-marker"}]},
        {"role": "assistant", "text": "Answer\n[Tool call]", "content_blocks": [{"type": "text", "text": "Answer"}, {"type": "tool_use", "name": "Lookup", "input": {}}]},
    ]
    path.write_text(json.dumps(document))
    return path


@pytest.mark.parametrize("source", ["claude-chat", "cowork-cloud", "claude-code-cloud"])
def test_cloud_compact_read_hides_tools_and_thinking(app, cloud_tool_history, source):
    document = json.loads(cloud_tool_history.read_text())
    document["source"] = source
    cloud_tool_history.write_text(json.dumps(document))
    result = CliRunner().invoke(app.cli, ["cloud", "read", "second", "--json", "--no-mark-read"])
    assert [turn["text"] for turn in json.loads(result.stdout)["turns"]] == ["Question", "Answer"]


@pytest.mark.parametrize("marker", ["internal-marker", "Lookup", "result-marker"])
def test_cloud_raw_read_preserves_details(app, cloud_tool_history, marker):
    result = CliRunner().invoke(app.cli, ["cloud", "read", "second", "--raw", "--json", "--no-mark-read"])
    assert marker in result.stdout


def test_cloud_list_counts_visible_turns(app, cloud_tool_history):
    result = CliRunner().invoke(app.cli, ["cloud", "chats", "--json"])
    assert next(row for row in json.loads(result.stdout) if row["uuid"] == "second")["turns"] == 2


def test_short_help_survives_legacy_help_cache(app):
    CliRunner().invoke(cloud_cli.cloud_group, ["--help"])
    namespaces.install(app.cli, lambda: iter(()), lambda: iter(()), app.LOGIN_PROFILES_DIR)
    assert CliRunner().invoke(app.cli, ["cloud", "-h"]).exit_code == 0


@pytest.mark.parametrize("path", ["local", "cloud", "cloud claude", "cloud chatgpt", "cloud codex", "cloud cowork", "cloud claude-code", "cloud claude pull"])
def test_nested_short_help(app, path):
    assert CliRunner().invoke(app.cli, [*path.split(), "-h"]).exit_code == 0


@pytest.mark.parametrize(("path", "expected"), [
    (["local"], ("claude", "codex", "cursor", "cursor-cli", "omp", "agy", "corpus")),
    (["cloud"], ("chatgpt", "claude-chat", "codex-cloud", "cowork-cloud", "claude-code-cloud")),
    (["cloud", "claude"], ("claude-chat",)),
    (["cloud", "codex"], ("codex-cloud",)),
])
def test_readers_discover_only_namespace_sources(app, monkeypatch, path, expected):
    seen = []
    monkeypatch.setattr(app, "_load_read_state", lambda: {})
    monkeypatch.setattr(app, "_iter_all_projects", lambda sources: seen.append(sources) or iter(()))
    CliRunner().invoke(app.cli, [*path, "chats", "--json"])
    assert seen == [expected]


def test_local_search_never_contacts_cloud(app, monkeypatch):
    monkeypatch.setattr(app, "_sessions_for_scope", lambda *args: [])
    monkeypatch.setattr(app, "_cursor_composer_ids_matching", lambda text: set())
    monkeypatch.setattr(app, "_chatgpt_accounts", lambda: pytest.fail("Local search contacted cloud authentication"))
    assert CliRunner().invoke(app.cli, ["local", "search", "needle", "--json"]).output == "[]\n"


def test_cloud_search_reads_cache_without_auth(app, monkeypatch):
    monkeypatch.setattr(app, "_sessions_for_scope", lambda *args: [])
    monkeypatch.setattr(app, "_chatgpt_accounts", lambda: pytest.fail("Cached search contacted authentication"))
    assert CliRunner().invoke(app.cli, ["cloud", "search", "needle", "--json"]).stdout == "[]\n"


def test_saved_reader_labels_cache(app, saved_conversations):
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "chats", "--json"])
    assert "Saved history" in result.stderr


def test_refresh_failure_does_not_return_saved_rows(app, saved_conversations, monkeypatch):
    monkeypatch.setattr(app, "_claude_accounts", lambda: iter(()))
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "chats", "--refresh", "--json"])
    assert result.stdout == ""


def test_refresh_invokes_sync_before_read(app, saved_conversations, monkeypatch):
    calls = []
    monkeypatch.delenv("ONE_CONV_SESSION_FILE", raising=False)
    monkeypatch.setattr(app, "_claude_accounts", lambda: iter([{"account_id": "personal"}]))
    monkeypatch.setattr(cloud_cli, "browser_provider", lambda *args, **kwargs: object())
    monkeypatch.setattr(cloud_cli, "synchronize", lambda *args, **kwargs: calls.append(kwargs["limit"]) or {})
    CliRunner().invoke(app.cli, ["cloud", "claude", "chats", "--refresh", "--json"])
    assert calls == [100]


@pytest.fixture
def refresh_accounts(app, monkeypatch, saved_conversations):
    calls = []
    monkeypatch.setattr(app, "_claude_accounts", lambda: iter([{"account_id": "work"}]))
    monkeypatch.setattr(app, "_chatgpt_accounts", lambda: iter([{"account_id": "personal"}, {"account_id": "work"}]))
    monkeypatch.setattr(cloud_cli, "browser_provider", lambda product, selector, accounts: (product, selector))
    monkeypatch.setattr(cloud_cli, "synchronize", lambda provider, product, limit: calls.append(provider) or {})
    return calls


def test_global_refresh_visits_all_supported_accounts(app, refresh_accounts):
    CliRunner().invoke(app.cli, ["cloud", "chats", "--refresh", "--json"])
    assert refresh_accounts == [("chatgpt", "personal"), ("chatgpt", "work"),
                                ("claude-chat", "work"), ("codex-cloud", "personal"), ("codex-cloud", "work"), ("cowork-cloud", "work"), ("claude-code-cloud", "work")]


def test_global_refresh_respects_source_filter(app, refresh_accounts):
    CliRunner().invoke(app.cli, ["cloud", "chats", "--refresh", "--source", "claude-chat", "--json"])
    assert refresh_accounts == [("claude-chat", "work")]


def test_global_refresh_keeps_stdout_json(app, refresh_accounts):
    result = CliRunner().invoke(app.cli, ["cloud", "chats", "--refresh", "--json"])
    assert [row["uuid"] for row in json.loads(result.stdout)] == ["second", "first"]


def test_global_refresh_errors_do_not_prevent_other_accounts(app, refresh_accounts, monkeypatch):
    from one_conv.providers.base import AuthenticationRequired
    def provider(product, selector, accounts):
        if product == "chatgpt":
            raise AuthenticationRequired("Reconnect ChatGPT")
        return product, selector
    monkeypatch.setattr(cloud_cli, "browser_provider", provider)
    CliRunner().invoke(app.cli, ["cloud", "chats", "--refresh", "--json"])
    assert refresh_accounts == [("claude-chat", "work"), ("codex-cloud", "personal"), ("codex-cloud", "work"), ("cowork-cloud", "work"), ("claude-code-cloud", "work")]


def test_global_refresh_with_no_accounts_fails(app, saved_conversations, monkeypatch):
    monkeypatch.setattr(app, "_claude_accounts", lambda: iter(()))
    monkeypatch.setattr(app, "_chatgpt_accounts", lambda: iter(()))
    result = CliRunner().invoke(app.cli, ["cloud", "chats", "--refresh", "--json"])
    assert result.exit_code == 1


@pytest.fixture
def opened(monkeypatch):
    calls = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs: calls.append(command))
    return calls


def test_login_never_prompts_for_keychain(app, opened, monkeypatch):
    monkeypatch.setattr(native_auth, "read_secret", lambda *args, **kwargs: pytest.fail("Login cannot prompt for Keychain"))
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "connect", "--login"])
    assert result.exit_code == 0


def test_login_opens_a_profile_only_one_conv_uses(app, opened):
    CliRunner().invoke(app.cli, ["cloud", "claude", "connect", "--login", "--browser", "chrome"])
    assert opened == [["open", "-na", "Google Chrome", "--args",
                       f"--user-data-dir={app.LOGIN_PROFILES_DIR / 'chrome' / 'claude-1'}",
                       "--no-first-run", "--no-default-browser-check", "https://claude.ai/login"]]


def test_login_profile_is_private(app, opened):
    CliRunner().invoke(app.cli, ["cloud", "claude", "connect", "--login"])
    assert (app.LOGIN_PROFILES_DIR / "chrome" / "claude-1").stat().st_mode & 0o777 == 0o700


def test_another_login_gets_its_own_profile(app, opened):
    (app.LOGIN_PROFILES_DIR / "chrome" / "claude-1").mkdir(parents=True)
    CliRunner().invoke(app.cli, ["cloud", "claude", "connect", "--login"])
    assert f"--user-data-dir={app.LOGIN_PROFILES_DIR / 'chrome' / 'claude-2'}" in opened[0]


@pytest.mark.parametrize(("product", "login", "url"), [
    ("claude", "claude-1", "https://claude.ai/login"),
    ("cowork", "claude-1", "https://claude.ai/login"),
    ("claude-code", "claude-1", "https://claude.ai/login"),
    ("chatgpt", "chatgpt-1", "https://chatgpt.com/auth/login"),
    ("codex", "chatgpt-1", "https://chatgpt.com/auth/login"),
])
def test_login_profile_follows_provider_site(app, opened, product, login, url):
    CliRunner().invoke(app.cli, ["cloud", product, "connect", "--login"])
    assert opened[0][4:] == [f"--user-data-dir={app.LOGIN_PROFILES_DIR / 'chrome' / login}",
                             "--no-first-run", "--no-default-browser-check", url]


def test_login_reopens_named_profile(app, opened):
    (app.LOGIN_PROFILES_DIR / "chrome" / "claude-1").mkdir(parents=True)
    (app.LOGIN_PROFILES_DIR / "chrome" / "claude-2").mkdir()
    CliRunner().invoke(app.cli, ["cloud", "claude", "connect", "--login", "--profile", "claude-1"])
    assert f"--user-data-dir={app.LOGIN_PROFILES_DIR / 'chrome' / 'claude-1'}" in opened[0]


def test_login_rejects_unknown_profile(app, opened):
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "connect", "--login", "--profile", "claude-9"])
    assert "No one-conv login named claude-9" in result.output


def test_profile_requires_login(app, monkeypatch):
    monkeypatch.setattr(native_auth, "read_secret", lambda *args, **kwargs: pytest.fail("A usage error cannot prompt"))
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "connect", "--profile", "claude-1"])
    assert result.exit_code == 2


def test_login_refuses_browser_without_separate_profiles(app, opened):
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "connect", "--login", "--browser", "arc"])
    assert "use --browser chrome" in result.output


def test_local_rejects_cloud_source(app):
    assert CliRunner().invoke(app.cli, ["local", "chats", "--source", "chatgpt"]).exit_code == 2


def test_legacy_reader_still_spans_every_source(app, monkeypatch):
    seen = []
    monkeypatch.setattr(app, "_load_read_state", lambda: {})
    monkeypatch.setattr(app, "_iter_all_projects", lambda sources: seen.append(sources) or iter(()))
    CliRunner().invoke(app.cli, ["chats", "--json"])
    assert seen == [app.SOURCES]


def test_legacy_chatgpt_help_remains_available(app):
    assert CliRunner().invoke(app.cli, ["chatgpt", "sync", "-h"]).exit_code == 0


@pytest.mark.parametrize(("product", "source"), [("claude", "claude-chat"), ("chatgpt", "chatgpt"), ("codex", "codex-cloud")])
def test_canonical_pull_routes_to_product(app, monkeypatch, product, source):
    monkeypatch.setattr(cloud_cli, "browser_provider", lambda *args, **kwargs: object())
    monkeypatch.setattr(cloud_cli, "synchronize", lambda provider, selected, limit: {"product": selected, "limit": limit})
    monkeypatch.delenv("ONE_CONV_SESSION_FILE", raising=False)
    result = CliRunner().invoke(app.cli, ["cloud", product, "pull", "--account", "personal", "--limit", "2"])
    assert json.loads(result.stdout) == {"product": source, "limit": 2}


def test_accounts_never_serialize_sessions(app, monkeypatch):
    monkeypatch.setattr(app, "_claude_accounts", lambda: iter([{
        "account_id": "personal", "session": object(), "cookies": {"secret": "hidden"},
    }]))
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "accounts", "--json"])
    assert json.loads(result.stdout) == [{"account_id": "personal", "email": None, "organization_id": None,
                                         "organization_label": None, "profile": None}]


def test_pull_automatically_selects_single_account(app, monkeypatch):
    monkeypatch.delenv("ONE_CONV_SESSION_FILE", raising=False)
    monkeypatch.setattr(app, "_claude_accounts", lambda: iter([{"account_id": "personal"}]))
    monkeypatch.setattr(cloud_cli, "browser_provider", lambda product, selector, *args, **kwargs: selector)
    monkeypatch.setattr(cloud_cli, "synchronize", lambda provider, product, limit: {"account": provider})
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "pull"])
    assert json.loads(result.stdout) == {"account": "personal"}


def test_pull_reports_inaccessible_browser_instead_of_managed_file(app, monkeypatch):
    monkeypatch.delenv("ONE_CONV_SESSION_FILE", raising=False)
    monkeypatch.setattr(app, "_claude_accounts", lambda: iter(()))
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "pull"])
    assert "No browser session is accessible without prompting" in result.output


def test_pull_without_session_names_the_connect_step(app, monkeypatch):
    monkeypatch.delenv("ONE_CONV_SESSION_FILE", raising=False)
    monkeypatch.setattr(app, "_claude_accounts", lambda: iter(()))
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "pull"])
    assert "Sign in to claude.ai in Chrome, then run `one-conv cloud claude connect`" in result.output


def test_accounts_json_stays_parseable_without_session(app, monkeypatch):
    monkeypatch.setattr(app, "_claude_accounts", lambda: iter(()))
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "accounts", "--json"])
    assert json.loads(result.stdout) == []


def test_accounts_without_session_names_the_connect_step(app, monkeypatch):
    monkeypatch.setattr(app, "_claude_accounts", lambda: iter(()))
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "accounts", "--json"])
    assert "Sign in to claude.ai in Chrome" in result.stderr


def test_public_process_reads_saved_claude_messages(tmp_path):
    account = tmp_path / "account"
    account.mkdir()
    (account / "thread.json").write_text(json.dumps({
        "source": "claude-chat", "session": "namespace-thread", "cwd": "claude-chat:namespace-account",
        "title": "Namespace example", "last": "2026-01-01T00:00:00Z",
        "turns": [{"role": "user", "text": "namespace-marker", "ts": "2026-01-01T00:00:00Z"}],
    }))
    result = subprocess.run([sys.executable, "-O", str(Path(__file__).parents[1] / "one_conv_cli.py"),
                             "cloud", "claude", "search", "namespace-marker", "--json"],
                            env={**os.environ, "ONE_CONV_CLOUD_CACHE": str(tmp_path)},
                            capture_output=True, text=True, check=True, timeout=10)
    assert json.loads(result.stdout)[0]["session"] == "namespace-thread"


@pytest.mark.parametrize(("domain", "cookie", "value"), [
    ("claude.ai", "sessionKey", "claude-session"),
    ("chatgpt.com", "__Secure-next-auth.session-token", "openai-session"),
])
def test_browser_discovery_keeps_provider_cookies_separate(app, monkeypatch, tmp_path, domain, cookie, value):
    store = tmp_path / "Cookies"
    with sqlite3.connect(store) as connection:
        connection.execute("CREATE TABLE cookies(host_key TEXT, name TEXT, encrypted_value BLOB)")
        connection.executemany("INSERT INTO cookies VALUES(?, ?, ?)", [
            (".claude.ai", "sessionKey", b"claude-session"),
            (".chatgpt.com", "__Secure-next-auth.session-token", b"openai-session"),
            ("unrelated.test", "sessionKey", b"unrelated-session"),
        ])
    monkeypatch.setattr(app, "CHATGPT_COOKIE_SOURCES", [("synthetic", str(store), "synthetic-service")])
    monkeypatch.setattr(app, "_chatgpt_keychain_key", lambda service: b"synthetic-key")
    monkeypatch.setattr(app, "_chatgpt_decrypt_cookie", lambda encrypted, key: encrypted.decode())
    assert list(app._chatgpt_cookie_jars(domain, cookie))[0][1] == {cookie: value}


def test_browser_discovery_reads_one_conv_login_profiles(app, monkeypatch):
    store = app.LOGIN_PROFILES_DIR / "synthetic" / "claude-1" / "Default" / "Cookies"
    store.parent.mkdir(parents=True)
    with sqlite3.connect(store) as connection:
        connection.execute("CREATE TABLE cookies(host_key TEXT, name TEXT, encrypted_value BLOB)")
        connection.execute("INSERT INTO cookies VALUES(?, ?, ?)", (".claude.ai", "sessionKey", b"login-session"))
    monkeypatch.setattr(app, "CHATGPT_COOKIE_SOURCES", [("synthetic", str(store.parent / "absent"), "synthetic-service")])
    monkeypatch.setattr(app, "_chatgpt_keychain_key", lambda service: b"synthetic-key")
    monkeypatch.setattr(app, "_chatgpt_decrypt_cookie", lambda encrypted, key: encrypted.decode())
    assert list(app._chatgpt_cookie_jars("claude.ai", "sessionKey")) == [
        ("synthetic/one-conv/claude-1", {"sessionKey": "login-session"})]


def test_connect_authorizes_only_selected_browser(app, monkeypatch):
    requests = []
    monkeypatch.setattr(native_auth, "read_secret", lambda service, **kwargs: requests.append((service, kwargs)) or b"synthetic")
    monkeypatch.setattr(app, "_claude_accounts", lambda: iter(()))
    CliRunner().invoke(app.cli, ["cloud", "claude", "connect", "--browser", "chrome"])
    assert requests == [("Chrome Safe Storage", {"authorize": True})]


def test_connect_does_not_log_secret(app, monkeypatch):
    monkeypatch.setattr(native_auth, "read_secret", lambda *args, **kwargs: b"synthetic-secret-marker")
    monkeypatch.setattr(app, "_claude_accounts", lambda: iter(()))
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "connect"])
    assert "synthetic-secret-marker" not in result.output


def test_denied_connect_does_not_discover_accounts(app, monkeypatch):
    monkeypatch.setattr(native_auth, "read_secret", lambda *args, **kwargs: None)
    monkeypatch.setattr(app, "_claude_accounts", lambda: pytest.fail("Denied connect cannot discover sessions"))
    result = CliRunner().invoke(app.cli, ["cloud", "claude", "connect"])
    assert "Browser credential access was not authorized" in result.output


def test_bridge_sync_failure_names_the_bridge_log(app, caplog):
    from one_conv.archive import sync_record
    app._archive_sync_health(sync_record({"failed": 1, "failures": ["cursor/x: ArchiveError: boom"], "finished": 1}), 5)
    assert str(Path(os.environ["ONE_CONV_LIVE_DIR"]) / "bridge" / "archive-sync.log") in caplog.text


def test_command_sync_failure_names_the_state_log(app, caplog, monkeypatch):
    from one_conv.archive import sync_record
    monkeypatch.setenv("ONE_CONV_ARCHIVE_URL", "https://archive.example.test")
    app._archive_sync_health(sync_record({"failed": 1, "failures": ["cursor/x: ArchiveError: boom"], "finished": 1}), 5)
    assert str(app.STATE_DIR / "archive-sync.log") in caplog.text


def test_cursor_ide_names_the_cursor_ide_source():
    assert namespaces.SourceChoice(namespaces.LOCAL_SOURCES).convert("cursor-ide", None, None) == "cursor"


@pytest.fixture
def orphaned_copy(app, monkeypatch, tmp_path):
    """A Claude conversation and the `.orphaned-...` copy Claude Code leaves beside it, both under one project."""
    handles = [app.SessionHandle(source="claude", uuid=uuid, project_cwd="/work", mtime=mtime, path=tmp_path / f"{uuid}.jsonl")
               for uuid, mtime in (("abc", 1.0), ("abc.orphaned-1-x", 2.0))]
    monkeypatch.setattr(app, "_this_node", lambda: None)
    monkeypatch.setattr(app, "_native_projects", lambda sources: ["/work"])
    monkeypatch.setattr(app, "_native_project_sessions", lambda project: handles)
    monkeypatch.setattr(app, "_archive_state", lambda: None)
    return handles


def test_full_session_id_wins_over_longer_ids_it_prefixes(app, orphaned_copy):
    assert app._address_handle("claude:abc").uuid == "abc"


def test_session_id_prefix_matching_two_ids_is_ambiguous(app, orphaned_copy):
    with pytest.raises(app.click.ClickException, match="Several conversations match"):
        app._address_handle("claude:ab")


# Names agents guess run the real command and stay out of help.
@pytest.mark.parametrize(("path", "alias"), [(["live"], "list"), (["live"], "read"), (["local"], "ls")])
def test_guessed_alias_is_absent_from_help(app, path, alias):
    commands = CliRunner().invoke(app.cli, [*path, "--help"]).output.split("Commands:\n")[1]
    assert alias not in [line.split()[0] for line in commands.splitlines() if line.strip()]


def test_live_list_runs_live_ls(app):
    live = app.cli.commands["live"]
    assert live.commands["list"].callback is live.commands["ls"].callback


def test_local_ls_lists_local_projects(app, monkeypatch):
    seen = []
    monkeypatch.setattr(app, "_load_read_state", lambda: {})
    monkeypatch.setattr(app, "_iter_all_projects", lambda sources: seen.append(sources) or iter(()))
    CliRunner().invoke(app.cli, ["local", "ls", "--json"])
    assert seen == [namespaces.LOCAL_SOURCES]


def test_live_read_opens_a_live_address(app, monkeypatch):
    seen = []

    def stop(address):
        seen.append(address)
        raise click.ClickException("stub")

    monkeypatch.setattr(app, "_address_handle", stop)
    CliRunner().invoke(app.cli, ["live", "read", "studio/claude:4f1a", "--no-mark-read"])
    assert seen == ["studio/claude:4f1a"]


def test_live_read_searches_local_history_only(app, monkeypatch):
    seen = []
    monkeypatch.setattr(app, "_iter_all_projects", lambda sources: seen.append(sources) or iter(()))
    CliRunner().invoke(app.cli, ["live", "read", "PROJECT", "--json"])
    assert seen == [namespaces.LOCAL_SOURCES]


@pytest.mark.parametrize("path", ["local search", "local find", "local pack", "cloud search", "cloud find", "cloud pack",
                                  "cloud claude search"])
def test_reader_that_marks_nothing_accepts_no_mark_read(app, path):
    # Options parse before eager --help runs, so an unknown flag fails here.
    assert CliRunner().invoke(app.cli, [*path.split(), "QUERY", "--no-mark-read", "--help"]).exit_code == 0


def test_no_mark_read_stays_out_of_search_help(app):
    assert "--no-mark-read" not in CliRunner().invoke(app.cli, ["local", "search", "--help"]).output


def test_local_search_runs_with_no_mark_read(app, monkeypatch):
    monkeypatch.setattr(app, "_sessions_for_scope", lambda *args: [])
    monkeypatch.setattr(app, "_cursor_composer_ids_matching", lambda text: set())
    assert CliRunner().invoke(app.cli, ["local", "search", "needle", "--no-mark-read", "--json"]).output == "[]\n"
