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
"""Codex transcripts that Codex compressed to `.jsonl.zst`, in every place that reads one."""

import json
import os
import random
import sys
import time
from pathlib import Path

import pytest

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    from backports import zstd

import one_conv_cli
from one_conv.live import codex, inventory, relief, spawn, spent, swarm_history
from one_conv.live.model import LiveSession
from test_archive import archive, fixture_env, run  # noqa: F401

THREAD = "01a2b3c4-0000-7000-8000-000000000001"
OTHER = "01a2b3c4-0000-7000-8000-000000000002"
CWD = "/example/quarry"
LONG_AGO = time.time() - 100 * 86400


def message(role, text, minute=0):
    kind = "input_text" if role == "user" else "output_text"
    return {"type": "response_item", "timestamp": f"2026-01-01T10:{minute:02}:00Z",
            "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}}


def write(home, *events, thread=THREAD):
    path = Path(home) / "sessions" / "2026" / "01" / "01" / f"rollout-2026-01-01T10-00-00-{thread}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"type": "session_meta", "payload": {"id": thread, "session_id": thread, "cwd": CWD}}
    path.write_text("".join(json.dumps(event) + "\n" for event in (meta, *events)))
    os.utime(path, (LONG_AGO, LONG_AGO))
    return path


def compress(path):
    """What Codex does to a transcript nothing wrote for a week."""
    packed, times = path.with_name(path.name + ".zst"), path.stat()
    packed.write_bytes(zstd.compress(path.read_bytes()))
    os.utime(packed, ns=(times.st_atime_ns, times.st_mtime_ns))
    path.unlink()
    return packed


@pytest.fixture
def env(tmp_path):
    return fixture_env(tmp_path)


@pytest.fixture
def chat(env):
    return write(env["CODEX_HOME"], message("user", "Quartz question"), message("assistant", "Quartz answer", 1),
                 {"type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {
                     "input_tokens": 50, "cached_input_tokens": 20, "output_tokens": 7}}}})


def local(env, *args):
    return run(env, "one_conv_cli.py", "local", *args, "--source", "codex", "--json")


READS = [("chats",), ("read", "quarry", "--no-mark-read"), ("thread", "quarry", "--no-mark-read"), ("find", "Quartz"),
         ("search", "Quartz"), ("search", "Quartz answer", "--ranked")]


@pytest.mark.parametrize("args", READS, ids=" ".join)
def test_compressing_a_session_changes_no_answer(env, chat, args):
    plain = local(env, *args)
    compress(chat)
    assert plain and local(env, *args) == plain


def test_a_compressed_session_is_read_whole(env, chat):
    compress(chat)
    assert [turn["text"] for turn in local(env, "thread", "quarry", "--no-mark-read")["turns"]] == ["Quartz question", "Quartz answer"]


def test_tokens_of_a_compressed_session_are_counted(env, chat):
    compress(chat)
    assert local(env, "find", "Quartz")[0]["tokens"] == 50 - 20 + 7


def test_a_read_session_stays_read_once_compressed(env, chat):
    local(env, "thread", "quarry")
    compress(chat)
    assert local(env, "chats")[0]["unread"] == 0


def test_a_session_in_both_forms_appears_once_as_its_plain_file(env, chat):
    plain = chat.read_bytes()
    compress(chat)
    chat.write_bytes(plain.replace(b"Quartz answer", b"Basalt answer"))
    assert local(env, "chats")[0]["threads"] == 1
    assert [row["text"] for row in local(env, "search", "answer")] == ["Basalt answer"]


def test_a_session_compressed_while_it_is_listed_stays_listed(env, chat, monkeypatch):
    monkeypatch.setattr(one_conv_cli, "CODEX_SESSION_DIRS", [Path(env["CODEX_HOME"]) / "sessions"])
    monkeypatch.setattr(one_conv_cli, "_codex_project_cache", None)
    (project,) = one_conv_cli._codex_iter_projects()
    compress(chat)
    assert [handle.uuid for handle in one_conv_cli._codex_project_sessions(project)] == [THREAD]


def damaged(path, keep):
    """`path` compressed, then cut after the share `keep` of its bytes."""
    packed = compress(path)
    packed.write_bytes(packed.read_bytes()[:int(packed.stat().st_size * keep)])
    return packed


@pytest.fixture(params=["cut at once", "cut late", "not zstd"])
def beside_a_damaged_one(env, chat, request):
    """The chat, and a damaged session whose start can be read when it was cut late."""
    noise = random.Random(7).randbytes(400_000).hex()
    path = write(env["CODEX_HOME"], message("user", "Quartz before the damage"), message("assistant", noise, 1), thread=OTHER)
    if request.param == "not zstd":
        compress(path).write_bytes(b"not a zstd frame")
    else:
        damaged(path, 0.9 if request.param == "cut late" else 0.001)
    return ["Quartz question", *(["Quartz before the damage"] if request.param == "cut late" else [])]


@pytest.mark.parametrize("args", [("search", "quartz"), ("search", "quartz", "--ranked")], ids=" ".join)
def test_a_damaged_session_hides_no_other(env, beside_a_damaged_one, args):
    result = run(env, "one_conv_cli.py", "local", *args, "--source", "codex", "--json", success=False)
    assert result.returncode == 0, result.stderr
    found = {row["text"] for row in json.loads(result.stdout) if row["role"] == "user"}
    assert found == set(beside_a_damaged_one) and OTHER in result.stderr


@pytest.mark.parametrize("args", [("chats",), ("read", "quarry", "--no-mark-read"), ("find", "Quartz question")], ids=" ".join)
def test_listings_survive_a_damaged_session(env, beside_a_damaged_one, args):
    assert "quarry" in json.dumps(local(env, *args))


# --- the archive ------------------------------------------------------------------


@pytest.fixture
def synced(env, chat, archive):  # noqa: F811
    """The chat archived from its plain file; returns the archive's client."""
    _, client, url = archive
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    assert sync(env)["uploaded"] == 1
    return client


def sync(env, *args):
    return run(env, "scripts/archive-sync.py", "--source", "codex", *args)


def test_compressing_an_archived_session_changes_nothing_in_the_archive(env, chat, synced):
    before = synced.list_conversations()
    compress(chat)
    assert sync(env) == {"uploaded": 0, "unchanged": 1}
    assert synced.list_conversations() == before


def test_an_archived_session_is_listed_once_when_compressed(env, chat, synced):
    compress(chat)
    assert local(env, "chats")[0]["threads"] == 1


def test_a_compressed_session_is_archived_as_its_plain_file(env, chat, archive):  # noqa: F811
    _, client, url = archive
    content = chat.read_bytes()
    compress(chat)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    assert sync(env)["uploaded"] == 1
    (row,) = client.list_conversations()
    assert row["locator"] == chat.name and client.read_capture(row["key"])["originals"] == {str(chat): content}


def test_a_compressed_session_is_freed_and_restored_as_its_plain_file(env, chat, synced):
    content = chat.read_bytes()
    packed = compress(chat)
    size = packed.stat().st_size
    result = sync(env, "--free-older-than", "30")
    assert (result["freed"], result["freed_bytes"]) == (1, size) and not packed.exists()
    assert run(env, "scripts/archive-sync.py", "--restore", THREAD) == {"restored": 1}
    assert chat.read_bytes() == content and chat.stat().st_mtime == pytest.approx(LONG_AGO)


def test_a_freed_session_written_again_is_not_uploaded_once_compressed(env, chat, synced):
    assert sync(env, "--free-older-than", "30")["freed"] == 1
    before = synced.list_conversations()
    compress(write(env["CODEX_HOME"], message("user", "only what came after")))
    result = run(env, "scripts/archive-sync.py", "--source", "codex", success=False)
    assert "was freed on" in result.stderr and synced.list_conversations() == before


def test_restore_refuses_to_hide_what_was_written_after_freeing(env, chat, synced):
    assert sync(env, "--free-older-than", "30")["freed"] == 1
    packed = compress(write(env["CODEX_HOME"], message("user", "only what came after")))
    result = run(env, "scripts/archive-sync.py", "--restore", THREAD, success=False)
    assert result.returncode == 1 and f"{packed} exists with different content" in result.stderr
    assert packed.exists() and not chat.exists()


def test_freeing_keeps_a_compressed_session_whose_content_differs(env, chat, synced):
    packed = compress(chat)
    sync(env)
    times, content = packed.stat(), zstd.decompress(packed.read_bytes())
    # One letter changed and neither size nor time: only comparing the content can tell.
    packed.write_bytes(zstd.compress(content.replace(b"Quartz answer", b"Quartz answes")))
    assert packed.stat().st_size == times.st_size
    os.utime(packed, ns=(times.st_atime_ns, times.st_mtime_ns))
    assert sync(env, "--free-older-than", "30")["kept"] == 1 and packed.exists()


def test_restore_leaves_a_session_that_is_only_compressed(env, chat, synced):
    packed = compress(chat)
    assert run(env, "scripts/archive-sync.py", "--restore", THREAD) == {"restored": 0}
    assert packed.exists() and not chat.exists()


def test_a_damaged_session_fails_alone_and_is_not_archived(env, chat, archive):  # noqa: F811
    _, client, url = archive
    noise = random.Random(7).randbytes(400_000).hex()
    damaged(write(env["CODEX_HOME"], message("user", noise), thread=OTHER), 0.9)
    env.update(ONE_CONV_ARCHIVE_URL=url, ONE_CONV_ARCHIVE_TOKEN="test-secret")
    result = run(env, "scripts/archive-sync.py", "--source", "codex", success=False)
    assert result.returncode == 1 and json.loads(result.stdout) == {"uploaded": 1, "unchanged": 0, "failed": 1}
    assert [row["session"] for row in client.list_conversations()] == [THREAD]


# --- live ---------------------------------------------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("OMP_HOME", str(tmp_path / "omp"))
    monkeypatch.setattr(spent, "_paths", {})
    return tmp_path / "codex"


ADDRESS = f"codex:{THREAD}"
BRIEF = spawn.with_reply_path("fix the parser", LiveSession("claude", OTHER))


def test_a_compressed_thread_can_still_be_messaged(home):
    compress(write(home))
    assert codex.stored_session(THREAD).cwd == CWD


def test_a_compressed_thread_is_nobodys_current_conversation(home):
    compress(write(home))
    assert codex.unattended(THREAD)


def test_the_brief_of_a_compressed_agent_is_found(home):
    compress(write(home, message("user", BRIEF)))
    assert "fix the parser" in relief.first_prompt(ADDRESS)


def test_a_compressed_agent_that_ran_out_of_credit_is_recognised(home):
    compress(write(home, {"type": "event_msg", "payload": {"type": "task_complete", "error": {
        "codex_error_info": "usage_limit_exceeded"}}}))
    assert spent.of("codex", ADDRESS, "") == spent.Spent()


def test_the_settings_of_a_compressed_session_are_read(home):
    path = compress(write(home, {"type": "turn_context", "payload": {"model": "gpt-6.3-astra", "approval_policy": "never"}}))
    assert inventory.settings_from(str(path), "codex") == ("gpt-6.3-astra", "yolo")


@pytest.fixture
def history(home):
    return swarm_history.History(lambda address: None)


def test_the_swarm_view_reads_a_compressed_brief(home, history):
    compress(write(home, message("user", BRIEF)))
    history.index()
    assert history.brief(ADDRESS).by == f"claude:{OTHER}"


def envelope(ident):
    return message("user", f'<one-conv-message from="claude:{OTHER}" id="{ident}">\nhello\n</one-conv-message>')


def test_the_swarm_view_follows_a_session_through_compression_and_resume(home, history):
    path = write(home, envelope("m1"))
    content = path.read_bytes()
    packed = compress(path)
    history.index()
    assert list(history.transcript(ADDRESS).messages) == ["m1"]
    packed.unlink()
    path.write_bytes(content + json.dumps(envelope("m2")).encode() + b"\n")
    history.index()
    assert list(history.transcript(ADDRESS).messages) == ["m1", "m2"]


def test_the_swarm_view_reads_what_came_just_before_compression(home, history):
    path = write(home, envelope("m1"))
    history.index()
    assert list(history.transcript(ADDRESS).messages) == ["m1"]
    with path.open("a") as handle:
        handle.write(json.dumps(envelope("m2")) + "\n")
    compress(path)
    history.index()
    assert list(history.transcript(ADDRESS).messages) == ["m1", "m2"]


def test_the_swarm_view_reads_past_a_damaged_session(home, history):
    compress(write(home)).write_bytes(b"not a zstd frame")
    history.index()
    assert history.brief(ADDRESS) is None and history.transcript(ADDRESS).messages == {}


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
