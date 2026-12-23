#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "pytest==9.1.1",
#     "pytest-xdist==3.8.0",
#     "click==8.3.3",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""The stub session: registered and reached like Claude Code, answering only the check's questions."""

import os
import subprocess
import threading
import time
import uuid

import pytest

from one_conv.live import claude, spawn, stub
from one_conv.live.model import LiveSession, envelope

WORD = "0123456789ab"
ASKER = LiveSession("claude", "asker")


def until(check):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if found := check():
            return found
        time.sleep(0.05)
    raise AssertionError("timed out")


@pytest.fixture
def running(tmp_path):
    """A stub served in a thread, with what it sent as (to, text, reply)."""
    sent = []
    session = stub.Stub("stub-1", str(tmp_path), send=lambda to, text, sender, reply: sent.append((to, text, reply)))
    session.sent = sent
    thread = threading.Thread(target=session.serve, daemon=True)
    thread.start()
    yield session
    session.stopped = True
    thread.join(timeout=10)
    session.close()


def listed() -> LiveSession:
    return next(session for session in claude.list_sessions() if session.id == "stub-1")


def test_a_stub_is_listed_as_a_reachable_claude_session(running):
    assert listed().delivery == "socket"


def test_a_question_is_answered_to_its_sender_without_expecting_a_reply(running):
    claude.deliver(listed(), envelope(stub.question(WORD), ASKER))
    until(lambda: running.sent)
    assert running.sent == [("claude:asker", f"check-answer {WORD}", "none")]


def test_a_delivered_message_is_in_the_transcript(running):
    claude.deliver(listed(), envelope("good morning", ASKER))
    assert until(lambda: "good morning" in claude.stored_transcript("stub-1").read_text())


@pytest.mark.parametrize("text", [
    envelope(stub.question(WORD), ASKER, reply="none"),
    envelope("rebase on main", ASKER),
    envelope(stub.answer(WORD), ASKER),
    stub.question(WORD),
], ids=["no reply expected", "another request", "an answer", "no sender"])
def test_anything_but_a_question_is_left_unanswered(text):
    assert stub.asked(text) is None


def test_a_question_in_a_spawn_brief_is_answered_to_the_spawner():
    assert stub.asked(spawn.with_reply_path(stub.question(WORD), ASKER)) == ("claude:asker", WORD)


def test_the_program_itself_answers_its_brief(running, tmp_path):
    """Run as `claude`, in its own environment: the answer reaches the session that started it."""
    brief = spawn.with_reply_path(stub.question(WORD), running.session)
    program = subprocess.Popen([str(stub.BINARY), "--", brief], cwd=tmp_path, stdout=subprocess.DEVNULL)
    try:
        assert until(lambda: f"\\n{stub.answer(WORD)}\\n" in claude.stored_transcript("stub-1").read_text())
    finally:
        program.terminate()
        program.wait(timeout=20)


def test_a_failed_answer_leaves_the_session_running(tmp_path):
    def broken(*_, **__):
        raise ModuleNotFoundError("click")
    session = stub.Stub("stub-1", str(tmp_path), send=broken)
    session.receive(envelope(stub.question(WORD), ASKER))
    text = session.transcript.read_text()
    session.close()
    assert "could not answer claude:asker: ModuleNotFoundError" in text


def test_a_closed_stub_is_no_longer_listed(tmp_path):
    stub.Stub("stub-1", str(tmp_path)).close()
    assert claude.list_sessions() == []


def test_the_stub_never_claims_a_login():
    assert subprocess.run([str(stub.BINARY), "auth", "status"], capture_output=True, check=False).returncode == 1


@pytest.fixture
def spawned(tmp_path):
    """The stub started in tmux by `live spawn`'s own code, by its full path: tmux looks names up on its server's PATH."""
    if spawn._tmux("-V").returncode:
        pytest.skip("tmux is not installed")
    command = spawn.launch("claude", "wait for messages", str(tmp_path), [])
    command.env = {name: os.environ[name] for name in ("CLAUDE_CONFIG_DIR", "ONE_CONV_LIVE_DIR")}
    command.argv[0] = str(stub.BINARY)
    name = f"oc-test-stub-{uuid.uuid4().hex[:8]}"
    spawn.start(name, str(tmp_path), command)
    yield name
    spawn._tmux("kill-session", "-t", f"={name}")


def test_live_spawn_starts_the_stub(spawned, tmp_path):
    found = spawn.wait_for(claude.list_sessions, set(), str(tmp_path), 60, lambda: spawn.tmux_taken(spawned))
    assert found.title == stub.TITLE
