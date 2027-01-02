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
#     "numpy==2.5.4",
#     "backports.zstd==1.8.0; python_version < '3.14'",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""Shared test isolation: no test may read or write the user's saved provider sessions or archive."""

import pytest


@pytest.fixture(autouse=True)
def isolated_session_vault(tmp_path, monkeypatch):
    monkeypatch.setenv("ONE_CONV_SESSION_VAULT", str(tmp_path / "session-vault"))
    monkeypatch.setenv("ONE_CONV_LOGIN_PROFILES", str(tmp_path / "login-profiles"))
    # Live relay state must never reach the user's real inboxes or registries.
    monkeypatch.setenv("ONE_CONV_LIVE_DIR", str(tmp_path / "live-relay"))
    # Caches derived from history must not land in the user's state directory either.
    monkeypatch.setenv("ONE_CONV_SEARCH_INDEX", str(tmp_path / "search-index.sqlite"))
    # agy history and config: readers and `live install` must never see the user's own.
    monkeypatch.setenv("ONE_CONV_AGY_HOME", str(tmp_path / "agy-home"))
    monkeypatch.setenv("ONE_CONV_AGY_CONFIG", str(tmp_path / "agy-config"))
    # Spawning claude writes onboarding and folder trust to its config, never the user's own.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    # Tests never ask GitHub for updates; test_update_check turns the check back on.
    monkeypatch.setenv("ONE_CONV_NO_UPDATE_CHECK", "1")


@pytest.fixture(autouse=True)
def no_real_usage(monkeypatch):
    """No test may start the developer's own harnesses to read what their subscriptions have left."""
    from one_conv.live import subs
    monkeypatch.setattr(subs, "READERS", {name: lambda max_age, name=name: subs.Sub(name, read=1.0) for name in subs.READERS})


@pytest.fixture(autouse=True)
def no_configured_archive(monkeypatch):
    """Commands run by tests must never sync to the developer's own archive."""
    monkeypatch.delenv("ONE_CONV_ARCHIVE_URL", raising=False)
    monkeypatch.delenv("ONE_CONV_ARCHIVE_TOKEN", raising=False)
    monkeypatch.delenv("ONE_CONV_ARCHIVE_ORIGIN", raising=False)
    monkeypatch.setenv("ONE_CONV_ARCHIVE_SYNC_MINUTES", "0")


@pytest.fixture(scope="session")
def relay_worker():
    """The Cloudflare Worker relay under `wrangler dev --local`, started once per test process."""
    from relay_worker import ENABLED, WorkerProcess
    if not ENABLED:
        pytest.skip("set ONE_CONV_TEST_RELAY_WORKER=1 to run the relay tests against the Worker")
    worker = WorkerProcess()
    yield worker
    worker.stop()
