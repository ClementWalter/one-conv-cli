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
"""Exercise real native readers, HTTP sync and unchanged CLI commands on isolated history."""
import base64
import copy
import dataclasses
import gzip
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import random
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import types
import zlib
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import pytest
import uvicorn

from archive.server import create_app
from archive.store import SQLiteStore
from relay_worker import BACKENDS
from one_conv.archive import (
    CHUNK_BYTES,
    ArchiveClient,
    ArchiveError,
    pack,
    split,
)

ROOT = Path(__file__).resolve().parents[1]


def serve(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()  # A request sent before the server is up waits instead of being refused.
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False, timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()

    def stop():
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()
    return f"http://127.0.0.1:{sock.getsockname()[1]}", stop


@pytest.fixture(params=BACKENDS)
def archive(request, tmp_path):
    """(store, client, url) of an archive whose shared token is "test-secret".

    The Worker's admin token plays the shared token's part (any origin); it has no local store.
    """
    if request.param == "worker":
        worker = request.getfixturevalue("relay_worker")
        worker.reset()
        url = worker.url + "/archive"
        yield None, ArchiveClient(url, "test-secret"), url
        return
    store = SQLiteStore(f"sqlite:///{tmp_path / 'archive.db'}")
    url, stop = serve(create_app(store, "test-secret"))
    yield store, ArchiveClient(url, "test-secret"), url
    stop()
    store.engine.dispose()


def local_store(store):
    """The Python archive's store; a test that writes it directly does not apply to the Worker."""
    if store is None:
        pytest.skip("writes the Python archive's database directly; relay-worker/test covers the Worker side")
    return store


@pytest.fixture
def large_listing(archive):
    """Repeated metadata makes HTTP compression observable over a real socket."""
    store, client, url = archive
    metadata = {"mtime": 1, "title": "A conversation in a shared project " * 100}
    local_store(store).put("key", "revision", metadata, "", {}, None)
    return client, url, {"items": [{**metadata, "key": "key", "revision": "revision"}], "next": None}


@pytest.mark.parametrize("encoding,expected", [("gzip", "gzip"), ("identity", None)])
def test_listing_compression_is_negotiated(large_listing, encoding, expected):
    _, url, _ = large_listing
    request = Request(url + "/v1/conversations", headers={
        "Authorization": "Bearer test-secret", "Accept-Encoding": encoding})
    with urlopen(request) as response:
        assert response.headers.get("Content-Encoding") == expected


def test_compressed_listing_reduces_wire_bytes(large_listing):
    _, url, expected = large_listing
    request = Request(url + "/v1/conversations", headers={
        "Authorization": "Bearer test-secret", "Accept-Encoding": "gzip"})
    with urlopen(request) as response:
        assert len(response.read()) < len(json.dumps(expected).encode()) / 4


def test_archive_client_decodes_compressed_listing(large_listing):
    client, _, expected = large_listing
    assert list(client.list_conversations()) == expected["items"]


@pytest.mark.parametrize("payload", [b"invalid gzip", gzip.compress(b"{}", mtime=0)[0:12]],
                         ids=["invalid-header", "truncated-stream"])
def test_archive_client_reports_invalid_compression(payload):
    from starlette.applications import Starlette
    from starlette.responses import Response
    from starlette.routing import Route

    async def compressed(request):
        return Response(payload, headers={"Content-Encoding": "gzip"})

    url, stop = serve(Starlette(routes=[Route("/v1/conversations", compressed)]))
    try:
        with pytest.raises(ArchiveError, match="invalid response"):
            ArchiveClient(url, "test-secret").request("conversations")
    finally:
        stop()


def test_archive_client_decodes_compressed_errors():
    from starlette.applications import Starlette
    from starlette.responses import Response
    from starlette.routing import Route

    async def compressed(request):
        return Response(gzip.compress(b'{"error":"compressed reason"}'), status_code=409,
                        headers={"Content-Encoding": "gzip"})

    url, stop = serve(Starlette(routes=[Route("/v1/conversations", compressed)]))
    try:
        with pytest.raises(ArchiveError, match="409.*compressed reason"):
            ArchiveClient(url, "test-secret").request("conversations")
    finally:
        stop()


# Keys on, around and between the parallel listing ranges' bounds, plus a non-hex key.
RANGE_KEYS = ["0a", "4", "40", "7f", "8", "8a", "c", "ff", "key"]


@pytest.fixture
def ranged_archive(archive):
    store, client, _ = archive
    for key in reversed(RANGE_KEYS):
        local_store(store).put(key, "revision", {"mtime": 1}, key, {}, None)
    return client


def test_listing_returns_every_key_once_in_order(ranged_archive):
    assert [row["key"] for row in ranged_archive.list_conversations()] == RANGE_KEYS


def test_listing_follows_pages_within_a_range(ranged_archive, monkeypatch):
    import archive.server
    monkeypatch.setattr(archive.server, "PAGE_SIZE", 1)
    assert [row["key"] for row in ranged_archive.list_conversations()] == RANGE_KEYS


def test_filtered_listing_returns_matching_keys(ranged_archive):
    assert [row["key"] for row in ranged_archive.list_conversations(query="8")] == ["8", "8a"]


def fixture_env(tmp_path):
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
        "CODEX_HOME": str(tmp_path / "codex"), "CURSOR_USER_DIR": str(tmp_path / "cursor"),
        "CURSOR_CLI_HOME": str(tmp_path / "cursor-cli"), "OMP_HOME": str(tmp_path / "omp"),
        "ONE_CONV_AGY_HOME": str(tmp_path / "agy"), "ONE_CONV_CLOUD_CACHE": str(tmp_path / "cloud"),
        # Without this, sync reads the developer's own saved ChatGPT conversations.
        "ONE_CONV_CHATGPT_CACHE": str(tmp_path / "chatgpt"), "AGENT_CONV_CHATGPT_CACHE": str(tmp_path / "chatgpt"),
        "ONE_CONV_LIVE_DIR": str(tmp_path / "live"),
        "ONE_CONV_STATE_DIR": str(tmp_path / "state"), "AGENT_CONV_STATE_DIR": str(tmp_path / "state")}
    return env


def write_claude(env, extra=False):
    path = Path(env["CLAUDE_CONFIG_DIR"]) / "projects" / "fixture" / "session-one.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"type": "user", "cwd": "/example/ancestry", "timestamp": "2026-01-01T10:00:00Z", "message": {"role": "user", "content": "Remember Quartz_100% and café?"}},
        {"type": "assistant", "cwd": "/example/ancestry", "timestamp": "2026-01-01T10:01:00Z", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "private reasoning"}, {"type": "tool_use", "name": "example", "input": {"z": 1, "a": 2}}, {"type": "text", "text": "The answer is forty-two."}]}}
    ]
    if extra:
        rows.append({"type": "user", "cwd": "/example/ancestry", "timestamp": "2026-01-01T10:02:00Z", "message": {"role": "user", "content": "An additional message"}})
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    return path


def write_codex(env):
    path = Path(env["CODEX_HOME"]) / "sessions" / "rollout-fixture.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    events = [{"type": "session_meta", "payload": {"id": "codex-fixture", "cwd": "/example/codex-fixture"}},
              {"type": "response_item", "timestamp": "2026-01-01T10:00:00Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Quartz question"}]}},
              {"type": "response_item", "timestamp": "2026-01-01T10:01:00Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Quartz answer"}]}}]
    path.write_text("\n".join(json.dumps(row) for row in events))
    return path


def run(env, script, *args, success=True):
    # The return code is checked below with stderr in the message, or returned to the caller.
    result = subprocess.run([sys.executable, str(ROOT / script), *args], env=env, text=True,
                            capture_output=True, check=False)
    if success:
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    return result


def test_native_sync_remote_only_parity_and_updates(tmp_path, archive):
    store, client, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    commands = [("chats",), ("find", "Quartz"), ("read", "ancestry"),
        ("read", "ancestry", "--expand", "--no-mark-read"),
        ("thread", "ancestry", "--no-mark-read"),
        ("thread", "ancestry", "--raw", "--no-mark-read"),
        ("thread", "ancestry", "--include-subagents", "--no-mark-read"),
        ("search", "Quartz_100%"), ("search", "CAFÉ"), ("search", "absent")]
    session_folder = path.with_suffix("")
    (session_folder / "tool-results").mkdir(parents=True)
    (session_folder / "tool-results" / "full-output.txt").write_text("complete tool output")
    (session_folder / "custom-title.json").write_text('{"title": "Ancestry"}')
    baseline = [run(env, "one_conv_cli.py", "local", *args, "--source", "claude", "--json") for args in commands]
    assert baseline[4]["turns"] == [
        {"ts": "2026-01-01T10:00:00Z", "role": "user", "text": "Remember Quartz_100% and café?"},
        {"ts": "2026-01-01T10:01:00Z", "role": "assistant", "text": "The answer is forty-two."}]
    assert len(baseline[7]) == 1
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    assert run(env, "scripts/archive-sync.py", "--source", "claude") == {"uploaded": 1, "unchanged": 0}
    assert run(env, "scripts/archive-sync.py", "--source", "claude") == {"uploaded": 0, "unchanged": 1}
    assert run(env, "one_conv_cli.py", "local", "read", "ancestry", "--source", "claude", "--json") == baseline[2]
    remote_env = {**env, "CLAUDE_CONFIG_DIR": str(tmp_path / "empty")}
    for args, expected in zip(commands, baseline):
        assert run(remote_env, "one_conv_cli.py", "local", *args, "--source", "claude", "--json") == expected
    metadata = next(iter(client.list_conversations()))
    old = client.read_capture(metadata["key"])
    assert old["originals"] == {str(p): p.read_bytes() for p in (path, *sorted(session_folder.rglob("*"))) if p.is_file()}
    write_claude(env, extra=True)
    assert run(env, "scripts/archive-sync.py", "--source", "claude")["uploaded"] == 1
    updated = run(remote_env, "one_conv_cli.py", "local", "thread", "ancestry", "--source", "claude", "--no-mark-read", "--json")
    assert updated["turns"][-1]["text"] == "An additional message"
    with pytest.raises(ArchiveError, match="409"):
        client.put(*pack(old), metadata["revision"])
    assert client.read_capture(metadata["key"], metadata["revision"]) == old
    assert path.exists()  # The test never removes native data to prove remote reads.
    if store is not None:  # The Worker's index is not a file to reopen.
        reopened = SQLiteStore(str(store.engine.url))
        assert reopened.read_conversation(metadata["key"]) == client.read_conversation(metadata["key"])
        reopened.engine.dispose()
    assert len(client.read_capture(metadata["key"])["turns"]) == 3


def test_auth_failure_and_unavailable_archive_are_visible(tmp_path, archive):
    _, _, url = archive
    with pytest.raises(ArchiveError, match="401"):
        list(ArchiveClient(url, "wrong").list_conversations())
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="wrong")
    result = run(env, "one_conv_cli.py", "local", "search", "Quartz", "--source", "claude", "--json", success=False)
    assert result.returncode == 0 and "401" in result.stderr and "native history only" in result.stderr
    assert len(json.loads(result.stdout)) == 1
    client = ArchiveClient(url, "test-secret")
    with pytest.raises(ArchiveError, match="422"):
        client.put({"source": "claude"}, {}, None)
    assert list(client.list_conversations()) == []


@pytest.mark.parametrize("source", ["cursor", "cursor-cli", "omp", "agy", "codex", "claude-chat"])
def test_other_sources_keep_native_thread_shape(tmp_path, archive, source):
    _, client, url = archive
    env = fixture_env(tmp_path)
    namespace = "local"
    if source == "cursor":
        project, text, native_root = "/example/cursor-fixture", "Quartz", "CURSOR_USER_DIR"
        path = Path(env[native_root]) / "globalStorage" / "state.vscdb"
        path.parent.mkdir(parents=True)
        workspace = Path(env[native_root]) / "workspaceStorage" / "workspace" / "workspace.json"
        workspace.parent.mkdir(parents=True)
        workspace.write_text(json.dumps({"folder": "file://" + project}))
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE composerHeaders (composerId, workspaceId, createdAt, lastUpdatedAt, isArchived, value)")
            conn.execute("INSERT INTO composerHeaders VALUES (?, ?, ?, ?, ?, ?)",
                ("cursor-fixture", "workspace", 1, 2, 0, json.dumps({"name": "Quartz title", "hasUnreadMessages": True})))
            conn.execute("CREATE TABLE cursorDiskKV (key, value)")
            conn.executemany("INSERT INTO cursorDiskKV VALUES (?, ?)", [
                ("composerData:cursor-fixture", json.dumps({"fullConversationHeadersOnly": [{"bubbleId": "one"}]})),
                ("bubbleId:cursor-fixture:one", json.dumps({"type": 1, "text": "Quartz question", "createdAt": "2026-01-01T10:00:00Z"}))])
    elif source == "cursor-cli":
        from test_cursor_cli import CWD, _write_chat
        _write_chat(Path(env["CURSOR_CLI_HOME"]))
        project, text = CWD, "widget"
        native_root = "CURSOR_CLI_HOME"
    elif source == "omp":
        from test_omp import CWD, _write_session
        _write_session(Path(env["OMP_HOME"]))
        project, text = CWD, "widget"
        native_root = "OMP_HOME"
    elif source == "agy":
        from test_agy import CWD, _write_conversation
        _write_conversation(Path(env["ONE_CONV_AGY_HOME"]))
        project, text = CWD, "widget"
        native_root = "ONE_CONV_AGY_HOME"
    elif source == "codex":
        project, text, native_root = "/example/codex-fixture", "Quartz", "CODEX_HOME"
        write_codex(env)
    else:
        namespace = "cloud"
        project, text, native_root = "claude-chat:account", "Quartz", "ONE_CONV_CLOUD_CACHE"
        path = Path(env[native_root]) / "account" / "conversation.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"source": source, "cwd": project, "session": "cloud-fixture", "complete": True,
            "turns": [{"role": "user", "ts": "2026-01-01T10:00:00Z", "text": "Quartz question"}]}))
    commands = [("search", text), ("read", project, "--expand", "--raw", "--no-mark-read")]
    if namespace == "cloud":
        commands[1] = ("read", "cloud-fixture", "--raw", "--no-mark-read")
    baseline = [run(env, "one_conv_cli.py", namespace, *args, "--source", source, "--json") for args in commands]
    assert baseline[0]
    assert (baseline[1] if namespace == "cloud" else baseline[1][0])["turns"]
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    assert run(env, "scripts/archive-sync.py", "--source", source)["uploaded"] == 1
    metadata = next(iter(client.list_conversations()))
    originals = client.read_conversation(metadata["key"])["originals"]
    assert set(originals) == {"cursorDiskKV", "composerHeaders"} if source == "cursor" else originals
    env[native_root] = str(tmp_path / "empty")
    for args, expected in zip(commands, baseline):
        assert run(env, "one_conv_cli.py", namespace, *args, "--source", source, "--json") == expected


def test_interrupted_upload_does_not_commit(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    capture = client.read_capture(next(iter(client.list_conversations()))["key"])
    capture["session"] = capture["summary"]["uuid"] = "interrupted"
    manifest, _chunks = pack(capture)
    # Every chunk is already stored; only the manifest commit is cut short.
    body = json.dumps({"manifest": manifest, "expected": None}).encode()
    target = urlsplit(url)
    with socket.create_connection((target.hostname, target.port)) as connection:
        connection.sendall(b"POST /v1/conversations HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer test-secret\r\n"
                           b"Content-Type: application/json\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body[:len(body) // 2])
    assert [row["session"] for row in client.list_conversations()] == ["session-one"]


def test_rewrites_advance_and_keep_earlier_revisions(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    row = next(iter(client.list_conversations()))
    manifest = client.read_conversation(row["key"])
    manifest["summary"]["uuid"] = "wrong"
    with pytest.raises(ArchiveError, match="422"):
        client.put(manifest, {}, row["revision"])
    # Provider edits, regenerations and parser upgrades all rewrite earlier turns.
    path.write_text(path.read_text().replace("forty-two", "edited"))
    assert run(env, "scripts/archive-sync.py", "--source", "claude") == {"uploaded": 1, "unchanged": 0}
    assert "edited" in client.read_capture(row["key"])["turns"][1]["blocks"][-1]["text"]
    assert "forty-two" in client.read_capture(row["key"], row["revision"])["turns"][1]["blocks"][-1]["text"]


def test_copies_from_two_installations_show_the_newest(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    # Another machine, or a reset state directory, uploads the same conversation under a new installation ID.
    second = {**env, "ONE_CONV_STATE_DIR": str(tmp_path / "state-two"), "AGENT_CONV_STATE_DIR": str(tmp_path / "state-two")}
    write_claude(env, extra=True)
    assert run(second, "scripts/archive-sync.py", "--source", "claude") == {"uploaded": 1, "unchanged": 0}
    assert len(list(client.list_conversations())) == 2
    for reader_env in (env, {**env, "CLAUDE_CONFIG_DIR": str(tmp_path / "empty")}):
        assert [row["threads"] for row in run(reader_env, "one_conv_cli.py", "local", "chats", "--source", "claude", "--json")] == [1]
        thread = run(reader_env, "one_conv_cli.py", "local", "thread", "ancestry", "--source", "claude", "--no-mark-read", "--json")
        assert thread["turns"][-1]["text"] == "An additional message"


def test_sync_skips_captures_whose_sources_are_untouched(tmp_path, archive):
    _, _client, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    assert run(env, "scripts/archive-sync.py", "--source", "claude") == {"uploaded": 0, "unchanged": 1}


@pytest.fixture
def left_a_notice(tmp_path, archive):
    """A synced Claude session that is then left a `--fyi` message, and the archive's client."""
    _, client, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    inbox = Path(env["ONE_CONV_LIVE_DIR"]) / "fyi" / "claude-session-one.jsonl"
    inbox.parent.mkdir(parents=True)
    inbox.write_text('{"id": "n1"}\n')
    return env, client


def test_sync_archives_the_notices_left_to_a_session(left_a_notice):
    env, client = left_a_notice
    run(env, "scripts/archive-sync.py", "--source", "claude")
    assert client.read_capture(client.list_conversations()[0]["key"])["originals"]["fyi.jsonl"] == b'{"id": "n1"}\n'


def test_restore_leaves_the_notices_out(left_a_notice):
    env, _ = left_a_notice
    run(env, "scripts/archive-sync.py", "--source", "claude")
    (Path(env["CLAUDE_CONFIG_DIR"]) / "projects" / "fixture" / "session-one.jsonl").unlink()
    assert run(env, "scripts/archive-sync.py", "--restore", "session-one") == {"restored": 1}


def test_sync_recaptures_a_rewrite_that_kept_the_modification_time(tmp_path, archive):
    _, _client, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    archived = path.stat().st_mtime_ns
    write_claude(env, extra=True)
    os.utime(path, ns=(archived, archived))
    assert run(env, "scripts/archive-sync.py", "--source", "claude") == {"uploaded": 1, "unchanged": 0}


def test_sync_recaptures_a_claude_sidecar_change_under_an_unchanged_transcript(tmp_path, archive):
    _, _client, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    sidecar = path.parent / "session-one" / "tool-results" / "result.txt"
    sidecar.parent.mkdir(parents=True)
    sidecar.write_text("first output")
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    archived = path.stat().st_mtime_ns
    sidecar.write_text("second, longer output")
    os.utime(path, ns=(archived, archived))
    assert run(env, "scripts/archive-sync.py", "--source", "claude") == {"uploaded": 1, "unchanged": 0}


def test_sync_recaptures_cursor_cli_turns_held_in_the_write_ahead_log(tmp_path, archive):
    from test_cursor_cli import CHAT_ID, _write_chat
    _, _client, url = archive
    env = fixture_env(tmp_path)
    _write_chat(Path(env["CURSOR_CLI_HOME"]))
    store = next(Path(env["CURSOR_CLI_HOME"]).rglob(f"{CHAT_ID}/store.db"))
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "cursor-cli")
    writer = sqlite3.connect(store)
    try:
        # The open connection keeps the committed turn in store.db-wal; store.db and meta.json stay as they were.
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO blobs VALUES (?, ?)", ("f" * 64, json.dumps(
            {"role": "assistant", "id": "msg_3", "content": [{"type": "text", "text": "Later reply."}]}).encode()))
        writer.commit()
        result = run(env, "scripts/archive-sync.py", "--source", "cursor-cli")
    finally:
        writer.close()
    assert result == {"uploaded": 1, "unchanged": 0}


def test_first_capture_of_a_checkpointed_cursor_cli_store_succeeds(tmp_path, archive):
    _, _client, url = archive
    env = fixture_env(tmp_path)
    from test_cursor_cli import _write_chat
    _write_chat(Path(env["CURSOR_CLI_HOME"]))
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    assert run(env, "scripts/archive-sync.py", "--source", "cursor-cli") == {"uploaded": 1, "unchanged": 0}


def load_sync_script():
    loader = importlib.machinery.SourceFileLoader("archive_sync_under_test", str(ROOT / "scripts/archive-sync.py"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def test_capture_skips_a_session_folder_that_is_itself_a_symlink(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (outside / "secret.txt").write_text("not part of any conversation")
    (path.parent / "session-one").symlink_to(outside, target_is_directory=True)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    originals = client.read_conversation(next(iter(client.list_conversations()))["key"])["originals"]
    assert not any("secret.txt" in name for name in originals)


def test_capture_refuses_a_session_folder_swapped_for_a_symlink_after_enumeration(tmp_path, monkeypatch):
    env = fixture_env(tmp_path)
    path = write_claude(env)
    folder = path.parent / "session-one"
    folder.mkdir()
    (folder / "result.txt").write_text("own tool output")
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (outside / "result.txt").write_text("EXTERNAL-SENTINEL")
    for name in ("CLAUDE_CONFIG_DIR", "ONE_CONV_STATE_DIR", "AGENT_CONV_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    sync = load_sync_script()
    reader = sync.load_reader()
    handle = next(h for p in reader._native_projects(("claude",)) for h in reader._native_project_sessions(p))
    enumerate_sources = sync.fingerprint

    def swap_after_enumeration(paths):
        stamp = enumerate_sources(paths)
        if folder.is_dir() and not folder.is_symlink():
            (folder / "result.txt").unlink()
            folder.rmdir()
            folder.symlink_to(outside, target_is_directory=True)
        return stamp

    monkeypatch.setattr(sync, "fingerprint", swap_after_enumeration)
    with pytest.raises(OSError):
        sync.capture(reader, handle, "origin")


def same_size_outside(path, outside):
    """An outside file with a sentinel, the same size and modification time as `path`, so only a
    symlink check can tell them apart (a size or time change would trip the capture's change check)."""
    outside.write_text(path.read_text().replace("Quartz", "QUARTZ"))
    times = path.stat()
    os.utime(outside, ns=(times.st_atime_ns, times.st_mtime_ns))


def symlinked_transcript(tmp_path, monkeypatch, source):
    """A capture handle whose transcript is a symlink to a file outside history holding a sentinel."""
    env = fixture_env(tmp_path)
    path = write_claude(env) if source == "claude" else write_codex(env)
    outside = tmp_path / "outside.jsonl"
    same_size_outside(path, outside)
    path.unlink()
    path.symlink_to(outside)
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "ONE_CONV_STATE_DIR", "AGENT_CONV_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    sync = load_sync_script()
    reader = sync.load_reader()
    handle = next(h for p in reader._native_projects((source,)) for h in reader._native_project_sessions(p))
    return sync, reader, handle


@pytest.mark.parametrize("source", ["claude", "codex"])
def test_capture_refuses_a_transcript_that_is_a_symlink(tmp_path, monkeypatch, source):
    sync, reader, handle = symlinked_transcript(tmp_path, monkeypatch, source)
    with pytest.raises(ArchiveError, match="symlink or not a regular file"):
        sync.capture(reader, handle, "origin")


def test_capture_refuses_a_transcript_swapped_for_a_symlink_during_capture(tmp_path, monkeypatch):
    env = fixture_env(tmp_path)
    path = write_claude(env)
    outside = tmp_path / "outside.jsonl"
    same_size_outside(path, outside)
    for name in ("CLAUDE_CONFIG_DIR", "ONE_CONV_STATE_DIR", "AGENT_CONV_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    sync = load_sync_script()
    reader = sync.load_reader()
    handle = next(h for p in reader._native_projects(("claude",)) for h in reader._native_project_sessions(p))
    enumerate_sources = sync.fingerprint

    def swap_after_the_first_check(paths):
        stamp = enumerate_sources(paths)
        if not path.is_symlink():
            path.unlink()
            path.symlink_to(outside)
        return stamp

    monkeypatch.setattr(sync, "fingerprint", swap_after_the_first_check)
    with pytest.raises(ArchiveError):
        sync.capture(reader, handle, "origin")


def test_capture_refuses_a_transcript_swapped_after_its_bytes_are_read(tmp_path, monkeypatch):
    """The reader parses turns by reopening the path; a swap between the protected read and that parse is caught."""
    env = fixture_env(tmp_path)
    path = write_claude(env)
    outside = tmp_path / "outside.jsonl"
    same_size_outside(path, outside)
    for name in ("CLAUDE_CONFIG_DIR", "ONE_CONV_STATE_DIR", "AGENT_CONV_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    sync = load_sync_script()
    reader = sync.load_reader()
    handle = next(h for p in reader._native_projects(("claude",)) for h in reader._native_project_sessions(p))
    read_originals = sync.original_records

    def swap_after_reading(*args):
        originals = read_originals(*args)
        if not path.is_symlink():
            path.unlink()
            path.symlink_to(outside)
        return originals

    monkeypatch.setattr(sync, "original_records", swap_after_reading)
    with pytest.raises(ArchiveError):
        sync.capture(reader, handle, "origin")


def test_capture_refuses_a_cursor_cli_meta_file_that_is_a_symlink(tmp_path, monkeypatch):
    from test_cursor_cli import CHAT_ID, _write_chat
    env = fixture_env(tmp_path)
    _write_chat(Path(env["CURSOR_CLI_HOME"]))
    meta = next(Path(env["CURSOR_CLI_HOME"]).glob(f"**/{CHAT_ID}/meta.json"))
    outside = tmp_path / "outside-meta.json"
    outside.write_text(meta.read_text())
    meta.unlink()
    meta.symlink_to(outside)
    for name in ("CURSOR_CLI_HOME", "ONE_CONV_STATE_DIR", "AGENT_CONV_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    sync = load_sync_script()
    reader = sync.load_reader()
    handle = next(h for p in reader._native_projects(("cursor-cli",)) for h in reader._native_project_sessions(p))
    with pytest.raises(ArchiveError, match="symlink or not a regular file"):
        sync.capture(reader, handle, "origin")


def write_omp_transcript(env):
    from test_omp import _write_session
    return _write_session(Path(env["OMP_HOME"]))


# Each source's transcript, one word in it, and that word uppercased: same size, so only the content differs.
PARSER_RACE_SOURCES = {
    "claude": (write_claude, "Quartz", "QUARTZ"),
    "codex": (write_codex, "Quartz", "QUARTZ"),
    "omp": (write_omp_transcript, "Widget", "WIDGET"),
}


@pytest.mark.parametrize("source", sorted(PARSER_RACE_SOURCES))
def test_capture_ignores_a_transcript_swapped_and_restored_during_the_parse(tmp_path, monkeypatch, source):
    """The reader parses a private copy of the captured bytes, so a swap made and undone while it parses changes nothing."""
    write, word, outside_word = PARSER_RACE_SOURCES[source]
    env = fixture_env(tmp_path)
    path = write(env)
    outside = tmp_path / "outside.jsonl"
    outside.write_text(path.read_text().replace(word, outside_word))
    times = path.stat()
    os.utime(outside, ns=(times.st_atime_ns, times.st_mtime_ns))
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "OMP_HOME", "ONE_CONV_STATE_DIR", "AGENT_CONV_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    sync = load_sync_script()
    reader = sync.load_reader()
    handle = next(h for p in reader._native_projects((source,)) for h in reader._native_project_sessions(p))
    parse = reader._handle_iter_turns
    parked = path.with_name("parked.jsonl")

    def swap_parse_restore(*args, **kwargs):
        path.rename(parked)
        path.symlink_to(outside)
        try:
            return parse(*args, **kwargs)
        finally:
            path.unlink()
            parked.rename(path)

    monkeypatch.setattr(reader, "_handle_iter_turns", swap_parse_restore)
    document = sync.capture(reader, handle, "origin")
    assert not any(outside_word in json.dumps(turn) for turn in document["turns"])


@pytest.fixture
def cursor_cli_title_swapped_at_discovery(tmp_path, monkeypatch):
    """A Cursor CLI chat whose meta.json was a link to an outside title only while discovery read it."""
    from test_cursor_cli import CHAT_ID, _write_chat
    env = fixture_env(tmp_path)
    _write_chat(Path(env["CURSOR_CLI_HOME"]))
    meta = next(Path(env["CURSOR_CLI_HOME"]).glob(f"**/{CHAT_ID}/meta.json"))
    outside = tmp_path / "outside-meta.json"
    outside.write_text(meta.read_text().replace("Fix the widget", "FIX THE WIDGET"))
    for name in ("CURSOR_CLI_HOME", "ONE_CONV_STATE_DIR", "AGENT_CONV_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    sync = load_sync_script()
    reader = sync.load_reader()
    parked = meta.with_name("parked.json")
    meta.rename(parked)
    meta.symlink_to(outside)
    try:
        handle = next(h for p in reader._native_projects(("cursor-cli",)) for h in reader._native_project_sessions(p))
    finally:
        meta.unlink()
        parked.rename(meta)
    return sync, reader, handle


def test_discovery_title_from_a_swapped_meta_file_is_not_archived(cursor_cli_title_swapped_at_discovery):
    sync, reader, handle = cursor_cli_title_swapped_at_discovery
    assert sync.capture(reader, handle, "origin")["summary"]["title"] == "Fix the widget"


def test_omp_title_comes_from_the_captured_transcript(tmp_path, monkeypatch):
    env = fixture_env(tmp_path)
    path = write_omp_transcript(env)
    for name in ("OMP_HOME", "ONE_CONV_STATE_DIR", "AGENT_CONV_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    sync = load_sync_script()
    reader = sync.load_reader()
    handle = next(h for p in reader._native_projects(("omp",)) for h in reader._native_project_sessions(p))
    stale = dataclasses.replace(handle, title_hint="A TITLE READ FROM ELSEWHERE")
    assert sync.capture(reader, stale, "origin")["summary"]["title"] == reader._omp_session_meta(path)["title"]


@pytest.mark.parametrize("source", ["codex", "omp"])
def test_capture_refuses_a_session_whose_cwd_differs_from_the_listing(tmp_path, monkeypatch, source):
    """A cwd read at discovery through a swapped file no longer matches the captured bytes, so capture refuses."""
    env = fixture_env(tmp_path)
    (write_codex if source == "codex" else write_omp_transcript)(env)
    for name in ("CODEX_HOME", "OMP_HOME", "ONE_CONV_STATE_DIR", "AGENT_CONV_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    sync = load_sync_script()
    reader = sync.load_reader()
    handle = next(h for p in reader._native_projects((source,)) for h in reader._native_project_sessions(p))
    listed_elsewhere = dataclasses.replace(handle, project_cwd="/somewhere/else")
    with pytest.raises(ArchiveError, match="metadata changed between listing and capture"):
        sync.capture(reader, listed_elsewhere, "origin")


def claude_handle(tmp_path, monkeypatch, project_cwd=None):
    env = fixture_env(tmp_path)
    write_claude(env)
    for name in ("CLAUDE_CONFIG_DIR", "ONE_CONV_STATE_DIR", "AGENT_CONV_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    sync = load_sync_script()
    reader = sync.load_reader()
    handle = next(h for p in reader._native_projects(("claude",)) for h in reader._native_project_sessions(p))
    return sync, reader, dataclasses.replace(handle, project_cwd=project_cwd) if project_cwd else handle


def test_capture_keeps_a_claude_cwd_its_transcript_holds(tmp_path, monkeypatch):
    sync, reader, handle = claude_handle(tmp_path, monkeypatch)
    assert sync.capture(reader, handle, "origin")["cwd"] == "/example/ancestry"


def test_capture_refuses_a_claude_cwd_neither_folder_nor_transcript_backs(tmp_path, monkeypatch):
    sync, reader, handle = claude_handle(tmp_path, monkeypatch, project_cwd="/SECRET_/ancestry")
    with pytest.raises(ArchiveError, match="metadata changed between listing and capture"):
        sync.capture(reader, handle, "origin")


def test_capture_keeps_a_claude_cwd_its_project_folder_name_encodes(tmp_path, monkeypatch):
    """A worktree session's transcript may never mention the folder's cwd; the folder name pins it."""
    sync, reader, handle = claude_handle(tmp_path, monkeypatch)
    worktree = handle.path.parent.parent / reader._encode_path("/example/ancestry/worktree")
    worktree.mkdir()
    moved = worktree / handle.path.name
    handle.path.rename(moved)
    relocated = dataclasses.replace(handle, path=moved, project_cwd="/example/ancestry/worktree")
    assert sync.capture(reader, relocated, "origin")["cwd"] == "/example/ancestry/worktree"


def test_encode_path_turns_every_non_alphanumeric_character_into_a_dash(tmp_path):
    reader = load_sync_script().load_reader()
    assert reader._encode_path("/Drive/me@mail.com/Mon Drive/a_b") == "-Drive-me-mail-com-Mon-Drive-a-b"


def test_capture_keeps_a_session_copied_into_a_folder_whose_name_has_spaces_and_at_signs(tmp_path, monkeypatch):
    """A session copied into a moved project keeps only the old cwd; the new folder's name pins the listed one."""
    sync, reader, handle = claude_handle(tmp_path, monkeypatch)
    moved_cwd = "/Drive/me@mail.com/Mon Drive/ancestry"
    folder = handle.path.parent.parent / "-Drive-me-mail-com-Mon-Drive-ancestry"
    folder.mkdir()
    copied = folder / handle.path.name
    shutil.copy(handle.path, copied)
    listed = dataclasses.replace(handle, path=copied, project_cwd=moved_cwd)
    assert sync.capture(reader, listed, "origin")["cwd"] == moved_cwd


def sync_while_written(tmp_path, monkeypatch, client, writing):
    """One in-process sync of the Claude fixture; with `writing`, an agent appends to it mid-capture."""
    sync, reader, handle = claude_handle(tmp_path, monkeypatch)
    summary = reader._handle_summary

    def append_then_summarize(parsed, cache):
        with handle.path.open("a") as stream:
            stream.write(json.dumps({"type": "user", "cwd": "/example/ancestry", "message": {"content": "more"}}) + "\n")
        return summary(parsed, cache)

    if writing:
        monkeypatch.setattr(reader, "_handle_summary", append_then_summarize)
    args = types.SimpleNamespace(source=["claude"], project=None, limit=0, lane="", free_older_than=None)
    lock = tmp_path / "sync.lock"
    lock.touch()
    return sync.sync(reader, client, "origin", args, lock)


def test_sync_defers_a_session_written_during_capture(tmp_path, monkeypatch, archive):
    _, client, _url = archive
    result, _failures = sync_while_written(tmp_path, monkeypatch, client, writing=True)
    assert result == {"uploaded": 0, "unchanged": 0, "busy": 1}


def test_sync_reports_no_failure_for_a_session_written_during_capture(tmp_path, monkeypatch, archive):
    _, client, _url = archive
    _result, failures = sync_while_written(tmp_path, monkeypatch, client, writing=True)
    assert failures == []


@pytest.fixture
def sync_of_a_deleted_session(tmp_path, monkeypatch, archive):
    """Result and failures of a sync whose session is deleted once it was listed."""
    sync, reader, handle = claude_handle(tmp_path, monkeypatch)
    capture = sync.capture

    def delete_then_capture(*args):
        handle.path.unlink()
        return capture(*args)

    monkeypatch.setattr(sync, "capture", delete_then_capture)
    args = types.SimpleNamespace(source=["claude"], project=None, limit=0, lane="", free_older_than=None)
    lock = tmp_path / "sync.lock"
    lock.touch()
    return sync.sync(reader, archive[1], "origin", args, lock)


def test_a_session_deleted_during_a_sync_is_not_a_failure(sync_of_a_deleted_session):
    assert sync_of_a_deleted_session[1] == []


def test_a_session_deleted_during_a_sync_is_counted(sync_of_a_deleted_session):
    assert sync_of_a_deleted_session[0]["gone"] == 1


def test_counts_of_an_earlier_sync_do_not_survive(tmp_path, archive):
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=archive[2], ONE_CONV_ARCHIVE_TOKEN="test-secret")
    state = Path(env["ONE_CONV_STATE_DIR"]) / "archive-sync.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"gone": 3}))
    run(env, "scripts/archive-sync.py", "--source", "claude")
    assert "gone" not in json.loads(state.read_text())


def test_missing_upload_file_is_not_ignored_if_native_session_is_also_gone(tmp_path, monkeypatch, archive):
    sync, reader, handle = claude_handle(tmp_path, monkeypatch)

    def missing_upload(*args):
        handle.path.unlink()
        (tmp_path / "upload-data").read_bytes()

    monkeypatch.setattr(archive[1], "put", missing_upload)
    args = types.SimpleNamespace(source=["claude"], project=None, limit=0, lane="", free_older_than=None)
    _, failures = sync.sync(reader, archive[1], "origin", args, tmp_path / "sync.lock")
    assert "upload-data" in "".join(failures)


def test_a_missing_capture_directory_is_not_mistaken_for_one_deleted_session(tmp_path, monkeypatch, archive):
    sync, reader, handle = claude_handle(tmp_path, monkeypatch)
    capture = sync.capture

    def move_parent(*args):
        handle.path.parent.rename(tmp_path / "moved")
        return capture(*args)

    monkeypatch.setattr(sync, "capture", move_parent)
    args = types.SimpleNamespace(source=["claude"], project=None, limit=0, lane="", free_older_than=None)
    _, failures = sync.sync(reader, archive[1], "origin", args, tmp_path / "sync.lock")
    assert "FileNotFoundError" in "".join(failures)


def test_sync_uploads_a_deferred_session_once_it_is_idle(tmp_path, monkeypatch, archive):
    _, client, _url = archive
    sync_while_written(tmp_path, monkeypatch, client, writing=True)
    result, _failures = sync_while_written(tmp_path, monkeypatch, client, writing=False)
    assert result == {"uploaded": 1, "unchanged": 0}


def test_capture_refuses_a_cursor_cli_chat_whose_captured_meta_has_no_cwd(tmp_path, monkeypatch):
    from test_cursor_cli import CHAT_ID, _write_chat
    env = fixture_env(tmp_path)
    _write_chat(Path(env["CURSOR_CLI_HOME"]))
    for name in ("CURSOR_CLI_HOME", "ONE_CONV_STATE_DIR", "AGENT_CONV_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    sync = load_sync_script()
    reader = sync.load_reader()
    handle = next(h for p in reader._native_projects(("cursor-cli",)) for h in reader._native_project_sessions(p))
    meta = next(Path(env["CURSOR_CLI_HOME"]).glob(f"**/{CHAT_ID}/meta.json"))
    content = json.loads(meta.read_text())
    content.pop("cwd")
    meta.write_text(json.dumps(content))
    with pytest.raises(ArchiveError, match="metadata changed between listing and capture"):
        sync.capture(reader, handle, "origin")


def test_capture_refuses_a_session_whose_id_differs_from_the_listing(tmp_path, monkeypatch):
    env = fixture_env(tmp_path)
    write_omp_transcript(env)
    for name in ("OMP_HOME", "ONE_CONV_STATE_DIR", "AGENT_CONV_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    sync = load_sync_script()
    reader = sync.load_reader()
    handle = next(h for p in reader._native_projects(("omp",)) for h in reader._native_project_sessions(p))
    with pytest.raises(ArchiveError, match="metadata changed between listing and capture"):
        sync.capture(reader, dataclasses.replace(handle, uuid="another-session"), "origin")


def test_read_regular_refuses_without_nofollow_opens(tmp_path, monkeypatch):
    sync = load_sync_script()
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    regular = tmp_path / "regular.txt"
    regular.write_text("own text")
    with pytest.raises(ArchiveError, match="no-follow file opens"):
        sync.read_regular(regular)


def test_read_regular_refuses_a_symlink(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("outside")
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    with pytest.raises(ArchiveError, match="symlink or not a regular file"):
        load_sync_script().read_regular(link)


def test_capture_refuses_a_swapped_session_folder_for_a_db_named_sidecar(tmp_path, monkeypatch):
    env = fixture_env(tmp_path)
    path = write_claude(env)
    folder = path.parent / "session-one"
    folder.mkdir()
    with sqlite3.connect(folder / "result.db") as conn:
        conn.execute("CREATE TABLE t (x)")
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    with sqlite3.connect(outside / "result.db") as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.execute("INSERT INTO t VALUES ('EXTERNAL-SENTINEL')")
    for name in ("CLAUDE_CONFIG_DIR", "ONE_CONV_STATE_DIR", "AGENT_CONV_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    sync = load_sync_script()
    reader = sync.load_reader()
    handle = next(h for p in reader._native_projects(("claude",)) for h in reader._native_project_sessions(p))
    enumerate_sources = sync.fingerprint

    def swap_after_enumeration(paths):
        stamp = enumerate_sources(paths)
        if folder.is_dir() and not folder.is_symlink():
            (folder / "result.db").unlink()
            folder.rmdir()
            folder.symlink_to(outside, target_is_directory=True)
        return stamp

    monkeypatch.setattr(sync, "fingerprint", swap_after_enumeration)
    with pytest.raises(OSError):
        sync.capture(reader, handle, "origin")


def test_read_source_refuses_a_swapped_session_folder(tmp_path):
    sync = load_sync_script()
    transcript = tmp_path / "session-one.jsonl"
    transcript.write_text("{}")
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (outside / "result.txt").write_text("EXTERNAL-SENTINEL")
    (tmp_path / "session-one").symlink_to(outside, target_is_directory=True)
    handle = type("Handle", (), {"source": "claude", "path": transcript, "uuid": "session-one"})()
    with pytest.raises(OSError):
        sync.read_source(handle, tmp_path / "session-one" / "result.txt")


def test_read_refuses_a_file_swapped_for_a_symlink_before_the_read(tmp_path):
    sync = load_sync_script()
    root = tmp_path / "session-one"
    root.mkdir()
    (tmp_path / "outside.txt").write_text("external secret payload")
    (root / "result.txt").symlink_to(tmp_path / "outside.txt")
    with pytest.raises(OSError):
        sync.read_inside(root, root / "result.txt")


def test_read_refuses_a_folder_swapped_for_a_symlink_before_the_read(tmp_path):
    sync = load_sync_script()
    root = tmp_path / "session-one"
    root.mkdir()
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (outside / "result.txt").write_text("external secret payload")
    (root / "tool-results").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        sync.read_inside(root, root / "tool-results" / "result.txt")


def test_read_inside_returns_a_regular_file(tmp_path):
    sync = load_sync_script()
    root = tmp_path / "session-one"
    (root / "tool-results").mkdir(parents=True)
    (root / "tool-results" / "result.txt").write_bytes(b"tool output")
    assert sync.read_inside(root, root / "tool-results" / "result.txt") == b"tool output"


def write_cursor_ide(env, text):
    path = Path(env["CURSOR_USER_DIR"]) / "globalStorage" / "state.vscdb"
    workspace = Path(env["CURSOR_USER_DIR"]) / "workspaceStorage" / "workspace" / "workspace.json"
    if not path.exists():
        path.parent.mkdir(parents=True)
        workspace.parent.mkdir(parents=True)
        workspace.write_text(json.dumps({"folder": "file:///example/cursor-fixture"}))
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE composerHeaders (composerId, workspaceId, createdAt, lastUpdatedAt, isArchived, value)")
            conn.execute("INSERT INTO composerHeaders VALUES (?, ?, ?, ?, ?, ?)",
                ("cursor-fixture", "workspace", 1, 2, 0, json.dumps({"name": "IDE title"})))
            conn.execute("CREATE TABLE cursorDiskKV (key, value)")
            conn.execute("INSERT INTO cursorDiskKV VALUES (?, ?)",
                ("composerData:cursor-fixture", json.dumps({"fullConversationHeadersOnly": [{"bubbleId": "one"}]})))
            conn.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("bubbleId:cursor-fixture:one", ""))
    with sqlite3.connect(path) as conn:
        # lastUpdatedAt stays at 2, as when Cursor rewrites a bubble without touching the header.
        conn.execute("UPDATE cursorDiskKV SET value = ? WHERE key = ?", (json.dumps(
            {"type": 1, "text": text, "createdAt": "2026-01-01T10:00:00Z"}), "bubbleId:cursor-fixture:one"))


def test_sync_recaptures_a_cursor_ide_row_change_under_an_unchanged_header(tmp_path, archive):
    _, _client, url = archive
    env = fixture_env(tmp_path)
    write_cursor_ide(env, "old IDE question")
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "cursor")
    write_cursor_ide(env, "updated IDE question")
    assert run(env, "scripts/archive-sync.py", "--source", "cursor") == {"uploaded": 1, "unchanged": 0}


def write_unused_cursor_chat(env):
    """A chat Cursor lists in its headers but never wrote records for."""
    path = Path(env["CURSOR_USER_DIR"]) / "globalStorage" / "state.vscdb"
    workspace = Path(env["CURSOR_USER_DIR"]) / "workspaceStorage" / "workspace" / "workspace.json"
    path.parent.mkdir(parents=True)
    workspace.parent.mkdir(parents=True)
    workspace.write_text(json.dumps({"folder": "file:///example/cursor-fixture"}))
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE composerHeaders (composerId, workspaceId, createdAt, lastUpdatedAt, isArchived, value)")
        conn.execute("INSERT INTO composerHeaders VALUES (?, ?, ?, ?, ?, ?)",
            ("cursor-unused", "workspace", 1, None, 0, json.dumps({"type": "head"})))
        conn.execute("CREATE TABLE cursorDiskKV (key, value)")


def test_sync_uploads_a_cursor_chat_with_a_null_bubble_row(tmp_path, archive):
    _, _client, url = archive
    env = fixture_env(tmp_path)
    write_cursor_ide(env, "IDE question")
    with sqlite3.connect(Path(env["CURSOR_USER_DIR"]) / "globalStorage" / "state.vscdb") as conn:
        conn.execute("INSERT INTO cursorDiskKV VALUES (?, NULL)", ("bubbleId:cursor-fixture:orphan",))
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    assert run(env, "scripts/archive-sync.py", "--source", "cursor") == {"uploaded": 1, "unchanged": 0}


def test_cursor_thread_skips_a_referenced_null_bubble(tmp_path):
    env = fixture_env(tmp_path)
    write_cursor_ide(env, "IDE question")
    with sqlite3.connect(Path(env["CURSOR_USER_DIR"]) / "globalStorage" / "state.vscdb") as conn:
        conn.execute("INSERT INTO cursorDiskKV VALUES (?, NULL)", ("bubbleId:cursor-fixture:orphan",))
        conn.execute("UPDATE cursorDiskKV SET value = ? WHERE key = ?", (json.dumps(
            {"fullConversationHeadersOnly": [{"bubbleId": "orphan"}, {"bubbleId": "one"}]}), "composerData:cursor-fixture"))
    thread = run(env, "one_conv_cli.py", "local", "thread", "/example/cursor-fixture", "--source", "cursor",
                 "--no-mark-read", "--json")
    assert [turn["text"] for turn in thread["turns"]] == ["IDE question"]


def test_sync_counts_an_unused_cursor_chat_as_empty(tmp_path, archive):
    _, _client, url = archive
    env = fixture_env(tmp_path)
    write_unused_cursor_chat(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    assert run(env, "scripts/archive-sync.py", "--source", "cursor") == {"uploaded": 0, "unchanged": 0, "empty": 1}


def test_sync_reconciles_an_archive_rolled_back_to_an_older_revision(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    sidecar = path.parent / "session-one" / "tool-results" / "result.txt"
    sidecar.parent.mkdir(parents=True)
    sidecar.write_text("old output")
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    key, old = next((row["key"], row["revision"]) for row in client.list_conversations())
    archived = path.stat().st_mtime_ns
    sidecar.write_text("new output, longer")
    os.utime(path, ns=(archived, archived))
    run(env, "scripts/archive-sync.py", "--source", "claude")
    current = next(iter(client.list_conversations()))["revision"]
    client.put(client.read_conversation(key, old), {}, current)
    run(env, "scripts/archive-sync.py", "--source", "claude")
    assert client.read_capture(key)["originals"][str(sidecar)] == b"new output, longer"


def test_capture_skips_symlinks_inside_a_claude_session_folder(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("not part of any conversation")
    folder = path.parent / "session-one"
    folder.mkdir()
    (folder / "linked.txt").symlink_to(outside)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    originals = client.read_conversation(next(iter(client.list_conversations()))["key"])["originals"]
    assert not any("linked.txt" in name for name in originals)


def test_capture_skips_symlinked_directories_inside_a_claude_session_folder(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (outside / "secret.txt").write_text("not part of any conversation")
    folder = path.parent / "session-one"
    folder.mkdir()
    (folder / "linked-dir").symlink_to(outside, target_is_directory=True)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    originals = client.read_conversation(next(iter(client.list_conversations()))["key"])["originals"]
    assert not any("secret.txt" in name for name in originals)


def test_unavailable_archive_warns_and_keeps_native_results(tmp_path):
    env = fixture_env(tmp_path)
    write_claude(env)
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    # Nothing listens there any more, so the connection is refused at once instead of timing out.
    env.update(ONE_CONV_ARCHIVE_URL=f"http://127.0.0.1:{port}", ONE_CONV_ARCHIVE_TOKEN="secret")
    for args in (("search", "Quartz"), ("chats",), ("thread", "ancestry", "--no-mark-read")):
        result = run(env, "one_conv_cli.py", "local", *args, "--source", "claude", "--json", success=False)
        assert result.returncode == 0 and "unavailable" in result.stderr and "native history only" in result.stderr
        assert json.loads(result.stdout)


def test_failed_capture_does_not_starve_older_history(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    older = path.with_name("older-unarchived.jsonl")
    older.write_bytes(path.read_bytes())
    os.utime(older, (path.stat().st_mtime - 20,) * 2)
    unreadable = path.with_suffix("") / "tool-results" / "output.txt"  # The newest conversation cannot be captured.
    unreadable.parent.mkdir(parents=True)
    unreadable.write_text("complete tool output")
    unreadable.chmod(0)
    try:
        result = run(env, "scripts/archive-sync.py", "--source", "claude", success=False)
    finally:
        unreadable.chmod(0o600)
    assert result.returncode == 1
    assert {row["session"] for row in client.list_conversations()} == {"older-unarchived"}
    assert "claude/session-one" in result.stderr and "PermissionError" in result.stderr
    assert json.loads(result.stdout) == {"uploaded": 1, "unchanged": 0, "failed": 1}


def test_an_older_local_copy_becomes_current(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    first = next(iter(client.list_conversations()))
    path.write_text(path.read_text().replace("forty-two", "restored from a backup"))
    os.utime(path, (first["mtime"] - 10,) * 2)
    assert run(env, "scripts/archive-sync.py", "--source", "claude") == {"uploaded": 1, "unchanged": 0}
    remote = {**env, "CLAUDE_CONFIG_DIR": str(tmp_path / "empty")}
    thread = run(remote, "one_conv_cli.py", "local", "thread", "ancestry", "--source", "claude", "--no-mark-read", "--json")
    assert thread["turns"][-1]["text"] == "The answer is restored from a backup."
    assert "forty-two" in json.dumps(client.read_capture(first["key"], first["revision"])["turns"])


def test_codex_rollouts_sharing_a_session_id_are_archived_separately(tmp_path, archive):
    _, _client, url = archive
    env = fixture_env(tmp_path)
    parent = write_codex(env)
    events = [json.loads(line) for line in parent.read_text().splitlines()]
    events[0]["payload"]["session_id"] = "shared-session"
    parent.write_text("\n".join(json.dumps(event) for event in events))
    subagent = parent.with_name("rollout-subagent.jsonl")
    events[1]["payload"]["content"][0]["text"] = "Subagent question"
    subagent.write_text("\n".join(json.dumps(event) for event in events))
    os.utime(parent, (time.time() - 60,) * 2)
    commands = [("chats",), ("thread", "codex-fixture", "--session", "shared", "--no-mark-read"),
                ("thread", "codex-fixture", "--nth", "2", "--no-mark-read"), ("search", "question")]
    baseline = [run(env, "one_conv_cli.py", "local", *args, "--source", "codex", "--json") for args in commands]
    assert baseline[1]["turns"][0]["text"] == "Subagent question"  # The newest rollout, as without an archive.
    assert baseline[2]["turns"][0]["text"] == "Quartz question"
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    assert run(env, "scripts/archive-sync.py", "--source", "codex") == {"uploaded": 2, "unchanged": 0}
    assert run(env, "scripts/archive-sync.py", "--source", "codex") == {"uploaded": 0, "unchanged": 2}
    for args, expected in zip(commands, baseline):
        assert run(env, "one_conv_cli.py", "local", *args, "--source", "codex", "--json") == expected
    remote = {**env, "CODEX_HOME": str(tmp_path / "empty")}
    for args, expected in zip(commands, baseline):
        assert run(remote, "one_conv_cli.py", "local", *args, "--source", "codex", "--json") == expected


def test_conversations_with_identical_times_keep_one_order(tmp_path, archive):
    _, _, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    stamp = path.stat().st_mtime
    for name in ("f", "c", "e", "a", "d", "b"):
        copy = path.with_name(f"session-{name}.jsonl")
        copy.write_bytes(path.read_bytes())
        os.utime(copy, (stamp, stamp))
    os.utime(path, (stamp, stamp))
    native = run(env, "one_conv_cli.py", "local", "read", "ancestry", "--source", "claude", "--json")
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    assert run(env, "scripts/archive-sync.py", "--source", "claude")["uploaded"] == 7
    remote = {**env, "CLAUDE_CONFIG_DIR": str(tmp_path / "empty")}
    assert run(remote, "one_conv_cli.py", "local", "read", "ancestry", "--source", "claude", "--json") == native


def test_collision_does_not_break_other_sources_or_projects(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    row = next(iter(client.list_conversations()))
    manifest = client.read_conversation(row["key"])
    manifest["origin"] = "second-machine"
    client.put(manifest, {}, None)
    assert run(env, "one_conv_cli.py", "local", "chats", "--source", "codex", "--json") == []
    manifest["cwd"] = manifest["summary"]["cwd"] = "/example/independent"
    client.put(manifest, {}, None)
    assert len(list(client.list_conversations())) == 3  # Both conflicting captures still exist.
    results = run(env, "one_conv_cli.py", "local", "search", "Quartz", "--project", "independent", "--source", "claude", "--json")
    assert len(results) == 1 and results[0]["cwd"] == "/example/independent"


def test_appends_upload_only_changed_tail_and_restore_every_revision(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    row = next(iter(client.list_conversations()))
    capture = client.read_capture(row["key"])
    native = random.Random(42).randbytes(3 * CHUNK_BYTES)  # Incompressible, several chunks long.
    capture["originals"] = {"record": native}
    expected = client.put(*pack(capture), row["revision"])["revision"]
    captures = [(expected, copy.deepcopy(capture))]
    for i in range(3):
        capture["mtime"] += 1
        text = f"Appended message {i}"
        capture["turns"].append({"ts": "", "role": "user", "blocks": [{"type": "text", "text": text}]})
        capture["search_text"].append(text)
        capture["originals"]["record"] += text.encode()
        manifest, chunks = pack(capture)
        missing = client.request("chunks/missing", {"digests": list(chunks)})["missing"]
        # Only the tails of turns, search text and the original record change.
        assert len(missing) == 3 and sum(len(chunks[d]) for d in missing) < CHUNK_BYTES
        expected = client.put(manifest, chunks, expected)["revision"]
        captures.append((expected, copy.deepcopy(capture)))
    for revision, saved in captures:
        assert client.read_capture(row["key"], revision) == saved


def test_capture_larger_than_one_request_round_trips(tmp_path):
    store = SQLiteStore(f"sqlite:///{tmp_path / 'archive.db'}")
    bound = 2 * CHUNK_BYTES
    url, stop = serve(create_app(store, "test-secret", max_request_bytes=bound))
    try:
        capture = {"origin": "large", "source": "claude", "cwd": "/example/large", "session": "large", "locator": "large.jsonl", "mtime": 1.0, "capture_version": "test", "account_label": None,
            "summary": {"uuid": "large", "source": "claude", "cwd": "/example/large", "start": "", "end": "",
                        "turns": 0, "tokens": None, "title": "Large"},
            "unread_native": None, "turns": [], "turns_with_subagents": None, "search_text": ["large session"],
            "originals": {"session.jsonl": random.Random(7).randbytes(3 * bound)}}
        with pytest.raises(ArchiveError, match="413"):
            ArchiveClient(url, "test-secret").put(*pack(capture), None)  # One default-sized batch exceeds this server.
        client = ArchiveClient(url, "test-secret", max_request_bytes=bound)
        receipt = client.put(*pack(capture), None)
        assert client.read_capture(receipt["key"]) == capture
    finally:
        stop()
        store.engine.dispose()


@pytest.mark.parametrize("source", ["claude", "codex"])
def test_archived_trace_uses_existing_local_views(tmp_path, archive, source):
    _, client, url = archive
    env = fixture_env(tmp_path)
    result_text = "tool-result-marker " + "x" * 1000 + " original-tail"
    if source == "claude":
        path = write_claude(env)
        events = [json.loads(line) for line in path.read_text().splitlines()]
        events.append({"type": "user", "cwd": "/example/ancestry", "timestamp": "2026-01-01T10:02:00Z",
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call-one", "content": result_text}]}})
        native_root = "CLAUDE_CONFIG_DIR"
        thinking = "private reasoning"
        tool = "example"
    else:
        path = Path(env["CODEX_HOME"]) / "sessions" / "rollout-trace.jsonl"
        path.parent.mkdir(parents=True)
        events = [{"type": "session_meta", "payload": {"id": "trace-fixture", "cwd": "/example/ancestry"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Inspect the file"}]}},
            {"type": "response_item", "payload": {"type": "reasoning", "summary": [{"text": "reasoning summary marker"}]}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "read_file", "call_id": "call-one", "arguments": '{"path":"example.txt"}'}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "call-one", "output": result_text}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Inspection complete"}]}}]
        native_root = "CODEX_HOME"
        thinking = "reasoning summary marker"
        tool = "read_file"
    # This event is deliberately outside the normalized reader's message schema.
    events.append({"type": "provider_metadata", "opaque": {"retained": "unparsed-event-marker"}})
    path.write_text("\n".join(json.dumps(event) for event in events) + "\n")
    commands = [("thread", "ancestry", "--no-mark-read"),
                ("thread", "ancestry", "--raw", "--no-mark-read"),
                ("search", "tool-result-marker")]
    baseline = [run(env, "one_conv_cli.py", "local", *args, "--source", source, "--json") for args in commands]
    compact = "\n".join(turn["text"] for turn in baseline[0]["turns"])
    raw = "\n".join(turn["text"] for turn in baseline[1]["turns"])
    assert thinking not in compact and "tool-result-marker" not in compact
    assert thinking in raw and tool in raw and "tool-result-marker" in raw
    assert "original-tail" in raw  # A tool result under TOOL_RESULT_CHARS is shown whole.
    assert baseline[2] == []  # Search keeps its existing prose-only contract.
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", source)
    row = next(iter(client.list_conversations()))
    captured = client.read_capture(row["key"])
    assert captured["originals"][str(path)] == path.read_bytes()
    assert any(block.get("content") == result_text for turn in captured["turns"] for block in turn["blocks"])
    env[native_root] = str(tmp_path / "empty")
    for args, expected in zip(commands, baseline):
        assert run(env, "one_conv_cli.py", "local", *args, "--source", source, "--json") == expected


def test_search_follows_the_newest_copy(tmp_path, archive):
    _, _, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    # Another machine holds a newer, edited copy of the same conversation.
    other = {**fixture_env(tmp_path / "other"), "ONE_CONV_ARCHIVE_URL": url, "ONE_CONV_ARCHIVE_TOKEN": "test-secret"}
    path = write_claude(other)
    path.write_text(path.read_text().replace("Quartz", "Basalt"))
    os.utime(path, (path.stat().st_mtime + 60,) * 2)
    run(other, "scripts/archive-sync.py", "--source", "claude")
    assert run(env, "one_conv_cli.py", "local", "search", "Quartz", "--source", "claude", "--json") == []
    assert len(run(env, "one_conv_cli.py", "local", "search", "Basalt", "--source", "claude", "--json")) == 1


def test_project_directories_sharing_a_cwd_list_each_thread_once(tmp_path, archive):
    _, _, url = archive
    env = fixture_env(tmp_path)
    first = write_claude(env)
    second = first.parent.with_name("fixture-renamed") / "session-two.jsonl"
    second.parent.mkdir()
    second.write_text(first.read_text().replace("forty-two", "forty-three"))
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    threads = run(env, "one_conv_cli.py", "local", "read", "ancestry", "--source", "claude", "--json")
    assert sorted(thread["uuid"] for thread in threads) == ["session-one", "session-two"]


def test_one_unreadable_archived_conversation_does_not_hide_other_results(tmp_path, archive):
    store, client, url = archive
    local_store(store)
    env = fixture_env(tmp_path)
    first = write_claude(env)
    first.with_name("session-two.jsonl").write_text(first.read_text().replace("forty-two", "forty-three"))
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    broken = next(row for row in client.list_conversations() if row["session"] == "session-two")
    with store.engine.begin() as conn:
        conn.execute(store.chunks.delete().where(store.chunks.c.digest.in_(client.read_conversation(broken["key"])["fields"]["turns"])))
    remote = {**env, "CLAUDE_CONFIG_DIR": str(tmp_path / "empty")}
    result = run(remote, "one_conv_cli.py", "local", "search", "Quartz", "--source", "claude", "--json", success=False)
    assert result.returncode == 0 and "session-two" in result.stderr and "404" in result.stderr
    assert [row["session"] for row in json.loads(result.stdout)] == ["session-one"]


@pytest.fixture
def one_broken_archived(tmp_path, archive):
    """Two Claude sessions held only in the archive, the second one's turns lost (HTTP 404)."""
    store, client, url = archive
    local_store(store)
    env = fixture_env(tmp_path)
    first = write_claude(env)
    first.with_name("session-two.jsonl").write_text(first.read_text().replace("forty-two", "forty-three"))
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    broken = next(row for row in client.list_conversations() if row["session"] == "session-two")
    with store.engine.begin() as conn:
        conn.execute(store.chunks.delete().where(store.chunks.c.digest.in_(client.read_conversation(broken["key"])["fields"]["turns"])))
    return {**env, "CLAUDE_CONFIG_DIR": str(tmp_path / "empty")}


def test_listing_a_project_with_a_broken_archived_conversation_succeeds(one_broken_archived):
    result = run(one_broken_archived, "one_conv_cli.py", "local", "read", "ancestry", "--source", "claude", "--json", success=False)
    assert result.returncode == 0


def test_listing_a_project_still_shows_the_readable_conversation(one_broken_archived):
    result = run(one_broken_archived, "one_conv_cli.py", "local", "read", "ancestry", "--source", "claude", "--json", success=False)
    assert "session-one" in [row["uuid"] for row in json.loads(result.stdout or "[]")]


def test_chats_with_a_broken_archived_conversation_succeeds(one_broken_archived):
    assert run(one_broken_archived, "one_conv_cli.py", "local", "chats", "--source", "claude", "--json", success=False).returncode == 0


def test_reading_the_broken_archived_thread_says_it_is_unavailable(one_broken_archived):
    result = run(one_broken_archived, "one_conv_cli.py", "local", "thread", "ancestry", "--source", "claude",
                 "--session", "session-two", "--json", success=False)
    assert result.returncode == 1 and "unavailable" in result.stderr and "Traceback" not in result.stderr


def test_archived_cloud_conversations_keep_their_account_label(tmp_path, archive):
    _, _, url = archive
    env = fixture_env(tmp_path)
    path = Path(env["ONE_CONV_CLOUD_CACHE"]) / "account" / "conversation.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"source": "claude-chat", "cwd": "claude-chat:acct-1", "session": "cloud-one", "complete": True,
        "account_label": "me@example.com", "turns": [{"role": "user", "ts": "2026-01-01T10:00:00Z", "text": "Quartz question"}]}))
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude-chat")
    env["ONE_CONV_CLOUD_CACHE"] = str(tmp_path / "empty")
    rows = run(env, "one_conv_cli.py", "cloud", "chats", "--source", "claude-chat", "--json")
    assert [row["account_label"] for row in rows] == ["me@example.com"]


def test_server_rejects_corrupt_chunks_and_manifests_without_chunks(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    content = b"chunk content"
    for data in (zlib.compress(b"other content"), zlib.compress(content) + b"trailing"):
        with pytest.raises(ArchiveError, match="422"):
            client.request("chunks", {"chunks": {hashlib.sha256(content).hexdigest(): base64.b64encode(data).decode()}})
    row = next(iter(client.list_conversations()))
    capture = client.read_capture(row["key"])
    capture["turns"].append({"ts": "", "role": "user", "blocks": [{"type": "text", "text": "Never uploaded"}]})
    with pytest.raises(ArchiveError, match="409.*chunks"):
        client.request("conversations", {"manifest": pack(capture)[0], "expected": row["revision"]})


def test_reader_upgrades_recapture_unchanged_sources(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    row = next(iter(client.list_conversations()))
    manifest = client.read_conversation(row["key"])
    manifest["capture_version"] = "an earlier one-conv"
    client.put(manifest, {}, row["revision"])
    assert run(env, "scripts/archive-sync.py", "--source", "claude") == {"uploaded": 1, "unchanged": 0}


def test_using_one_conv_syncs_in_the_background(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret", ONE_CONV_ARCHIVE_SYNC_MINUTES="15")
    # Any command starts it, including one that never reads the archive, and returns without waiting.
    assert run(env, "one_conv_cli.py", "cloud", "providers", success=False).returncode == 0
    deadline = time.time() + 60
    while not list(client.list_conversations()) and time.time() < deadline:
        time.sleep(0.5)
    assert [row["session"] for row in client.list_conversations()] == ["session-one"]
    state = Path(env["ONE_CONV_STATE_DIR"]) / "archive-sync.json"
    while "succeeded" not in json.loads(state.read_text()) and time.time() < deadline:
        time.sleep(0.5)
    assert json.loads(state.read_text())["uploaded"] == 1


def test_failing_or_missing_syncs_are_reported_on_every_command(tmp_path, archive):
    _, _, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    unreadable = path.with_suffix("") / "tool-results" / "output.txt"
    unreadable.parent.mkdir(parents=True)
    unreadable.write_text("complete tool output")
    unreadable.chmod(0)
    try:
        run(env, "scripts/archive-sync.py", "--source", "claude", success=False)
    finally:
        unreadable.chmod(0o600)
    for _ in range(2):
        result = run(env, "one_conv_cli.py", "local", "chats", "--source", "claude", "--json", success=False)
        assert result.returncode == 0 and "Archive sync at" in result.stderr and "claude/session-one" in result.stderr
    state = Path(env["ONE_CONV_STATE_DIR"]) / "archive-sync.json"
    state.write_text(json.dumps({"requested": time.time() - 2 * 86400, "started": time.time() - 2 * 86400}))
    result = run(env, "one_conv_cli.py", "local", "chats", "--source", "claude", "--json", success=False)
    assert "has not completed in the last day" not in result.stderr  # Automatic sync is off.
    env["ONE_CONV_ARCHIVE_SYNC_MINUTES"] = str(3 * 24 * 60)  # On, but not yet due again: nothing starts.
    result = run(env, "one_conv_cli.py", "local", "chats", "--source", "claude", "--json", success=False)
    assert "has not completed in the last day" in result.stderr


@pytest.mark.parametrize("source", ["claude", "codex"])
def test_freeing_deletes_only_verified_files_and_restore_brings_them_back(tmp_path, archive, source):
    _, _, url = archive
    env = fixture_env(tmp_path)
    old = time.time() - 100 * 86400
    if source == "claude":
        path, session, project = write_claude(env), "session", "ancestry"
        folder = path.with_suffix("")
        (folder / "tool-results").mkdir(parents=True)
        (folder / "tool-results" / "output.txt").write_text("complete tool output")
        files = [path, folder / "tool-results" / "output.txt"]
    else:
        path, session, project = write_codex(env), "rollout-fixture", "codex-fixture"
        files = [path]
    # Same size and exact time, different bytes: the sync's stamp cannot see it, so only free's byte check can.
    tampered = files[-1]
    for item in files:
        os.utime(item, (old, old))
    originals = {item: item.read_bytes() for item in files}
    commands = [("thread", project, "--raw", "--no-mark-read"), ("search", "Quartz"), ("chats",)]
    baseline = [run(env, "one_conv_cli.py", "local", *args, "--source", source, "--json") for args in commands]
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", source)
    times = tampered.stat()
    # One letter changed inside the text, so the transcript still parses and keeps its size.
    tampered.write_bytes(originals[tampered].replace(b"Quartz", b"Quarts") if source == "codex"
                         else bytes(b ^ 1 for b in originals[tampered]))
    os.utime(tampered, ns=(times.st_atime_ns, times.st_mtime_ns))
    result = run(env, "scripts/archive-sync.py", "--source", source, "--free-older-than", "30", success=False)
    assert result.returncode == 0 and json.loads(result.stdout)["kept"] == 1 and "differ from the archived capture" in result.stderr
    assert all(item.exists() for item in files)
    tampered.write_bytes(originals[tampered])
    os.utime(tampered, ns=(times.st_atime_ns, times.st_mtime_ns))
    result = run(env, "scripts/archive-sync.py", "--source", source, "--free-older-than", "30")
    assert result["freed"] == 1 and result["freed_bytes"] == sum(map(len, originals.values()))
    assert not any(item.exists() for item in files) and not path.with_suffix("").exists()
    for args, expected in zip(commands, baseline):
        assert run(env, "one_conv_cli.py", "local", *args, "--source", source, "--json") == expected
    (Path(env["ONE_CONV_STATE_DIR"]) / "archive-origin").unlink()  # Restore works after the installation ID is lost.
    assert run(env, "scripts/archive-sync.py", "--restore", session) == {"restored": len(files)}
    assert {item: item.read_bytes() for item in originals} == originals and path.stat().st_mtime == old
    for args, expected in zip(commands, baseline):
        assert run(env, "one_conv_cli.py", "local", *args, "--source", source, "--json") == expected


DAMAGED_SYNC_STATES = [
    {"failed": 1, "finished": "yesterday", "failures": ["prior failure"]},
    {"failed": 1, "finished": 0, "failures": [None]},
    {"failed": 1, "finished": float("inf"), "failures": ["x"]},
    {"failed": 1, "finished": 10 ** 1000, "failures": ["x"]},
    {"failed": "many", "error": 3, "failures": "not a list"},
    {"succeeded": "never", "requested": [], "started": {"a": 1}},
]


@pytest.mark.parametrize("state", DAMAGED_SYNC_STATES)
def test_damaged_sync_state_does_not_break_an_unrelated_command(tmp_path, state):
    env = fixture_env(tmp_path)
    env.update(ONE_CONV_ARCHIVE_URL="http://127.0.0.1:1", ONE_CONV_ARCHIVE_TOKEN="t", ONE_CONV_ARCHIVE_SYNC_MINUTES="0")
    state_dir = Path(env["ONE_CONV_STATE_DIR"])
    state_dir.mkdir(parents=True)
    # Written as raw text: json.dumps would refuse Infinity in strict mode and a 1001-digit int is valid JSON.
    (state_dir / "archive-sync.json").write_text(json.dumps(state, allow_nan=True))
    assert run(env, "one_conv_cli.py", "cloud", "providers", success=False).returncode == 0


def complete_row():
    """An archive listing row with every field the readers use, as the sync script writes it."""
    return {"key": "k1", "revision": "r1", "source": "claude", "cwd": "/example/ancestry", "session": "s1",
            "locator": "s1.jsonl", "mtime": 1000.0, "unread_native": None, "account_label": None,
            "summary": {"uuid": "s1", "source": "claude", "cwd": "/example/ancestry", "start": "", "end": "",
                        "turns": 2, "tokens": None, "title": "a title"}}


def without(field):
    row = copy.deepcopy(complete_row())
    if field.startswith("summary."):
        del row["summary"][field.removeprefix("summary.")]
    else:
        del row[field]
    return row


def test_a_complete_listing_row_is_valid():
    from one_conv.archive import valid_row
    assert valid_row(complete_row())


@pytest.mark.parametrize("field", ["key", "revision", "source", "cwd", "session", "locator", "mtime",
                                   "unread_native", "account_label", "summary", "summary.uuid", "summary.source",
                                   "summary.cwd", "summary.start", "summary.end", "summary.turns",
                                   "summary.tokens", "summary.title"])
def test_a_listing_row_missing_a_required_field_is_invalid(field):
    from one_conv.archive import valid_row
    assert not valid_row(without(field))


@pytest.mark.parametrize("field, value", [("turns", 10 ** 1000), ("tokens", 10 ** 1000), ("turns", -1), ("tokens", True)])
def test_a_listing_row_with_an_unusable_count_is_invalid(field, value):
    from one_conv.archive import valid_row
    row = complete_row()
    row["summary"][field] = value
    assert not valid_row(row)


def test_damaged_listing_cache_still_lists_its_complete_rows(tmp_path):
    env = fixture_env(tmp_path)
    env.update(ONE_CONV_ARCHIVE_URL="http://127.0.0.1:1", ONE_CONV_ARCHIVE_TOKEN="t", ONE_CONV_ARCHIVE_SYNC_MINUTES="0")
    state_dir = Path(env["ONE_CONV_STATE_DIR"])
    state_dir.mkdir(parents=True)
    rows = [complete_row(), {**complete_row(), "key": "k2", "session": "s2", "summary": {}}]
    (state_dir / "archive-listing.json").write_text(json.dumps({"url": "http://127.0.0.1:1", "listed": 1000.0, "rows": rows}))
    result = run(env, "one_conv_cli.py", "local", "chats", "--source", "claude", "--json", success=False)
    assert [row["cwd"] for row in json.loads(result.stdout)] == ["/example/ancestry"]


@pytest.mark.parametrize("cached", [
    {"url": "http://127.0.0.1:1", "listed": "then", "rows": []},
    {"url": "http://127.0.0.1:1", "listed": 1000.0, "rows": [{"source": "claude"}, None, 7]},
    {"url": "http://127.0.0.1:1", "listed": 1000.0, "rows": "not a list"},
    {"url": "http://127.0.0.1:1", "listed": 1000.0, "rows": [{**complete_row(), "summary": {}}]},
    {"url": "http://127.0.0.1:1", "listed": 1000.0, "rows": [{k: v for k, v in complete_row().items() if k != "locator"}]},
])
def test_damaged_listing_cache_does_not_break_local_reads(tmp_path, cached):
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL="http://127.0.0.1:1", ONE_CONV_ARCHIVE_TOKEN="t", ONE_CONV_ARCHIVE_SYNC_MINUTES="0")
    state_dir = Path(env["ONE_CONV_STATE_DIR"])
    state_dir.mkdir(parents=True)
    (state_dir / "archive-listing.json").write_text(json.dumps(cached))
    assert run(env, "one_conv_cli.py", "local", "chats", "--source", "claude", "--json", success=False).returncode == 0


@pytest.mark.parametrize("value, expected", [
    (1000, 1000.0), (1000.5, 1000.5), (-1, None), (float("inf"), None), (float("nan"), None),
    (10 ** 1000, None), (True, None), ("1000", None), (None, None)])
def test_timestamp_accepts_only_representable_numbers(value, expected):
    from one_conv.archive import timestamp
    assert timestamp(value) == expected


@pytest.fixture
def old_synced_claude(tmp_path, archive):
    """A Claude session older than the free cutoff, already captured in the archive."""
    _, _, url = archive
    env = fixture_env(tmp_path)
    env["ONE_CONV_LIVE_DIR"] = str(tmp_path / "live")
    path = write_claude(env)
    old = time.time() - 100 * 86400
    os.utime(path, (old, old))
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    return env, path


def free_claude(env):
    return run(env, "scripts/archive-sync.py", "--source", "claude", "--free-older-than", "30", success=False)


def test_free_keeps_a_session_registered_as_running(old_synced_claude):
    env, path = old_synced_claude
    holder = subprocess.Popen(["sleep", "60"])
    try:
        sessions = Path(env["CLAUDE_CONFIG_DIR"]) / "sessions"
        sessions.mkdir()
        (sessions / f"{holder.pid}.json").write_text(json.dumps(
            {"pid": holder.pid, "sessionId": "session-one", "cwd": "/example/ancestry", "status": "idle"}))
        free_claude(env)
    finally:
        holder.kill()
    assert path.exists()


def test_free_reports_why_a_running_session_was_kept(old_synced_claude):
    env, _ = old_synced_claude
    holder = subprocess.Popen(["sleep", "60"])
    try:
        sessions = Path(env["CLAUDE_CONFIG_DIR"]) / "sessions"
        sessions.mkdir()
        (sessions / f"{holder.pid}.json").write_text(json.dumps(
            {"pid": holder.pid, "sessionId": "session-one", "cwd": "/example/ancestry", "status": "idle"}))
        result = free_claude(env)
    finally:
        holder.kill()
    assert "its session is running (claude:session-one)" in result.stderr


@pytest.mark.skipif(shutil.which("lsof") is None, reason="needs lsof to see open files")
def test_free_keeps_a_transcript_another_process_holds_open(old_synced_claude):
    env, path = old_synced_claude
    with path.open():
        free_claude(env)
    assert path.exists()


def test_free_leaves_folders_behind_a_symlinked_session_folder(old_synced_claude, tmp_path):
    env, path = old_synced_claude
    outside = tmp_path / "outside" / "empty-subfolder"
    outside.mkdir(parents=True)
    path.with_suffix("").symlink_to(outside.parent, target_is_directory=True)
    free_claude(env)
    assert outside.is_dir()


class SwappingArchive:
    """Holds a conversation's exact bytes, and replaces its session folder with a symlink to
    an outside folder the moment it acknowledges the freed marker, as a racing process could."""

    def __init__(self, originals, folder, outside):
        self.originals, self.folder, self.outside = originals, folder, outside

    def read_conversation(self, key, revision):
        return {"originals": self.originals}

    def request(self, path, body):
        return {"missing": []}

    def put(self, manifest, chunks, revision):
        self.folder.rename(self.folder.with_name("parked"))
        self.folder.symlink_to(self.outside, target_is_directory=True)


@pytest.fixture
def free_racing_a_folder_swap(monkeypatch, tmp_path):
    """Run free() on a Claude session whose folder is swapped for a symlink during the archive acknowledgement."""
    loader = importlib.machinery.SourceFileLoader("archive_sync_free", str(ROOT / "scripts" / "archive-sync.py"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    monkeypatch.setitem(sys.modules, loader.name, module)
    loader.exec_module(module)
    base = tmp_path / "projects" / "fixture"
    folder = base / "session-one" / "tool-results"
    folder.mkdir(parents=True)
    transcript, sidecar = base / "session-one.jsonl", folder / "output.txt"
    transcript.write_text('{"type": "user"}\n')
    sidecar.write_text("verified tool output")
    outside = tmp_path / "outside"
    (outside / "tool-results").mkdir(parents=True)
    (outside / "tool-results" / "output.txt").write_text("an unrelated file outside history")
    paths = [transcript, sidecar]
    originals = {str(path): [name for name, _ in split(path.read_bytes())] for path in paths}
    monkeypatch.setattr(module, "source_paths", lambda reader, handle: paths)
    monkeypatch.setattr(module, "running_reason", lambda handle, paths: None)
    handle = types.SimpleNamespace(source="claude", path=transcript, uuid="session-one")
    result = module.free(None, SwappingArchive(originals, base / "session-one", outside), handle,
                         {"key": "k", "revision": "r"})
    return result, base, outside


@pytest.fixture
def without_nofollow_folders(monkeypatch):
    """This interpreter as a system without O_DIRECTORY/O_NOFOLLOW would look (Windows, for one)."""
    monkeypatch.delattr(os, "O_DIRECTORY", raising=False)
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    loader = importlib.machinery.SourceFileLoader("archive_sync_portable", str(ROOT / "scripts" / "archive-sync.py"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    monkeypatch.setitem(sys.modules, loader.name, module)
    loader.exec_module(module)
    return module


def test_sync_script_imports_without_nofollow_folder_operations(without_nofollow_folders):
    assert callable(without_nofollow_folders.main)


def test_free_refuses_clearly_without_nofollow_folder_operations(without_nofollow_folders, tmp_path):
    with pytest.raises(ArchiveError, match="no-follow folder operations"):
        without_nofollow_folders.PinnedFiles(tmp_path, [])


def test_free_racing_a_folder_swap_leaves_the_outside_file(free_racing_a_folder_swap):
    _, _, outside = free_racing_a_folder_swap
    assert (outside / "tool-results" / "output.txt").read_text() == "an unrelated file outside history"


def test_free_racing_a_folder_swap_deletes_the_verified_file(free_racing_a_folder_swap):
    _, base, _ = free_racing_a_folder_swap
    assert not (base / "parked" / "tool-results" / "output.txt").exists()


def test_free_racing_a_folder_swap_deletes_the_transcript(free_racing_a_folder_swap):
    _, base, _ = free_racing_a_folder_swap
    assert not (base / "session-one.jsonl").exists()


def test_free_racing_a_folder_swap_reports_the_verified_bytes(free_racing_a_folder_swap):
    size, _, _ = free_racing_a_folder_swap
    assert size == len('{"type": "user"}\n') + len("verified tool output")


def test_free_still_frees_an_idle_unopened_session(old_synced_claude):
    env, path = old_synced_claude
    free_claude(env)
    assert not path.exists()


def test_a_freed_conversation_written_again_does_not_replace_its_archive(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    old = time.time() - 100 * 86400
    os.utime(path, (old, old))
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    assert run(env, "scripts/archive-sync.py", "--source", "claude", "--free-older-than", "30")["freed"] == 1
    shutil.rmtree(env["ONE_CONV_STATE_DIR"])  # The archive, not local state, remembers what was freed here.
    archived = list(client.list_conversations())
    path.write_text(json.dumps({"type": "user", "cwd": "/example/ancestry", "timestamp": "2026-01-02T10:00:00Z",
                                "message": {"role": "user", "content": "Continued after freeing"}}) + "\n")
    result = run(env, "scripts/archive-sync.py", "--source", "claude", success=False)
    assert result.returncode == 1 and f"{path} was freed on" in result.stderr and "--restore session-one" in result.stderr
    assert list(client.list_conversations()) == archived
    result = run(env, "scripts/archive-sync.py", "--restore", "session-one", success=False)
    assert result.returncode == 1 and "exists with different content" in result.stderr
    path.unlink()
    assert run(env, "scripts/archive-sync.py", "--restore", "session-one") == {"restored": 1}
    assert run(env, "scripts/archive-sync.py", "--source", "claude") == {"uploaded": 1, "unchanged": 0}  # A new installation.


def test_restore_prefers_the_exact_session_over_longer_ids(tmp_path, archive):
    _, _, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    orphan = path.with_name("session-one.orphaned-1786441964419-f1222adc.jsonl")  # Claude Code leaves these.
    orphan.write_bytes(path.read_bytes())
    old = time.time() - 100 * 86400
    for item in (path, orphan):
        os.utime(item, (old, old))
    originals = {item: item.read_bytes() for item in (path, orphan)}
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    assert run(env, "scripts/archive-sync.py", "--source", "claude", "--free-older-than", "30")["freed"] == 2
    assert run(env, "scripts/archive-sync.py", "--restore", "session-one") == {"restored": 1}
    assert path.read_bytes() == originals[path] and not orphan.exists()
    assert run(env, "scripts/archive-sync.py", "--restore", "session-one.orphaned") == {"restored": 1}
    assert {item: item.read_bytes() for item in originals} == originals


@pytest.mark.parametrize("escape", ["outside history", "through a symbolic link"])
def test_restore_writes_only_inside_native_history(tmp_path, archive, escape):
    _, client, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    outside = tmp_path / "outside"
    outside.mkdir()
    if escape == "outside history":
        planted = outside / "planted.jsonl"
    else:
        (path.parent.parent / "linked").symlink_to(outside)
        planted = path.parent.parent / "linked" / "planted.jsonl"
    row = next(iter(client.list_conversations()))
    manifest = client.read_conversation(row["key"])
    manifest["originals"][str(planted)] = manifest["originals"][str(path)]
    client.put(manifest, {}, row["revision"])
    path.unlink()
    result = run(env, "scripts/archive-sync.py", "--restore", "session-one", success=False)
    assert result.returncode == 1 and "nothing was restored" in result.stderr
    assert not path.exists() and not any(outside.iterdir())


def test_restore_skips_newer_copies_this_machine_cannot_hold(tmp_path, archive):
    _, client, url = archive
    env = fixture_env(tmp_path)
    path = write_claude(env)
    original = path.read_bytes()
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    manifest = client.read_conversation(next(iter(client.list_conversations()))["key"])
    elsewhere = {"/another/home/.claude/projects/fixture/" + Path(name).name: parts for name, parts in manifest["originals"].items()}
    client.put({**manifest, "origin": "another-machine", "mtime": manifest["mtime"] + 60, "originals": elsewhere}, {}, None)
    path.unlink()
    assert run(env, "scripts/archive-sync.py", "--restore", "session-one") == {"restored": 1}
    assert path.read_bytes() == original


def test_damaged_state_files_and_settings_do_not_break_commands(tmp_path, archive):
    _, _, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    state = Path(env["ONE_CONV_STATE_DIR"])
    state.mkdir()
    damaged = ("archive-sync.json", "archive-listing.json", "archive-freed.json")
    for name in damaged:
        (state / name).write_text('{"truncated')
    native = run(env, "one_conv_cli.py", "local", "chats", "--source", "claude", "--json")
    unreachable = {**env, "ONE_CONV_ARCHIVE_URL": "http://127.0.0.1:1", "ONE_CONV_ARCHIVE_TOKEN": "test-secret"}
    result = run(unreachable, "one_conv_cli.py", "local", "chats", "--source", "claude", "--json", success=False)
    assert result.returncode == 0 and json.loads(result.stdout) == native and "Showing native history only" in result.stderr
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret", ONE_CONV_ARCHIVE_SYNC_MINUTES="soon")
    result = run(env, "one_conv_cli.py", "local", "chats", "--source", "claude", "--json", success=False)
    assert result.returncode == 0 and json.loads(result.stdout) == native and "Ignoring ONE_CONV_ARCHIVE_SYNC_MINUTES" in result.stderr
    deadline = time.time() + 60  # The invalid interval falls back to the default, so a sync starts and repairs the state.
    while "succeeded" not in (state / "archive-sync.json").read_text() and time.time() < deadline:
        time.sleep(0.5)
    assert json.loads((state / "archive-sync.json").read_text())["uploaded"] == 1
    if os.name == "posix":
        for name in ("archive-sync.json", "archive-listing.json", "archive-sync.log", "archive-sync.lock", "archive-origin"):
            assert not (state / name).exists() or (state / name).stat().st_mode & 0o777 == 0o600, name


def held_sync_lock(env):
    """Another process holds the sync lock, as a running sync does."""
    lock = Path(env["ONE_CONV_STATE_DIR"]) / "archive-sync.lock"
    lock.parent.mkdir(exist_ok=True)
    return subprocess.Popen([sys.executable, "-c", "import fcntl,sys,time; f=open(sys.argv[1],'w');"
                             " fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(60)", str(lock)],
                            stdout=subprocess.PIPE, text=True)


def test_a_running_sync_makes_another_skip(tmp_path, archive):
    _, _, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    holder = held_sync_lock(env)
    holder.stdout.readline()
    try:
        assert run(env, "scripts/archive-sync.py", "--source", "claude") == {"skipped": "another sync is running"}
    finally:
        holder.kill()
        holder.wait()


def test_a_running_sync_does_not_block_another_lane(tmp_path, archive):
    _, _, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    holder = held_sync_lock(env)
    holder.stdout.readline()
    try:
        assert run(env, "scripts/archive-sync.py", "--source", "claude", "--lane", "ide") == {"uploaded": 1, "unchanged": 0}
    finally:
        holder.kill()
        holder.wait()


def test_a_killed_sync_does_not_block_the_next_one(tmp_path, archive):
    _, _, url = archive
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    holder = held_sync_lock(env)
    holder.stdout.readline()
    holder.kill()
    holder.wait()
    assert run(env, "scripts/archive-sync.py", "--source", "claude") == {"uploaded": 1, "unchanged": 0}


def test_offline_archive_keeps_archived_conversations_listed(tmp_path):
    store = SQLiteStore(f"sqlite:///{tmp_path / 'archive.db'}")
    url, stop = serve(create_app(store, "test-secret"))
    env = fixture_env(tmp_path)
    write_claude(env)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    run(env, "scripts/archive-sync.py", "--source", "claude")
    remote = {**env, "CLAUDE_CONFIG_DIR": str(tmp_path / "empty")}
    online = run(remote, "one_conv_cli.py", "local", "chats", "--source", "claude", "--json")
    stop()
    store.engine.dispose()
    result = run(remote, "one_conv_cli.py", "local", "chats", "--source", "claude", "--json", success=False)
    assert result.returncode == 0 and json.loads(result.stdout) == online and "archive's listing from" in result.stderr
    result = run(remote, "one_conv_cli.py", "local", "thread", "ancestry", "--source", "claude", "--json", success=False)
    assert result.returncode != 0 and "stored only in the archive, which is unavailable" in result.stderr


def test_local_listing_ignores_corpus_files(tmp_path):
    env = {**fixture_env(tmp_path), "ONE_CONV_CORPUS": str(tmp_path / "corpus")}
    (tmp_path / "claude" / "projects").mkdir(parents=True)
    path = tmp_path / "corpus" / "box" / "claude" / "-work" / "session.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"source": "claude", "session": "session", "machine": "box", "cwd": "/work",
                                "turns": [{"ts": "2026-01-01T10:00:00Z", "role": "user", "text": "hello"}]}))
    assert run(env, "one_conv_cli.py", "local", "chats", "--json") == []
