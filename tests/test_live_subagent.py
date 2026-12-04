"""A Claude Code subagent has no live address: one-conv finds it from its transcript and refuses to act for it."""

import json
import os
import time

import pytest
from click.testing import CliRunner

from one_conv.live import claude, router, spawn
from one_conv.live.cli import build_live_group
from one_conv.live.model import LiveSession

SESSION = LiveSession("claude", "c1", "/work/app")
# The shell Claude Code's Bash tool starts: it evals the command, quotes escaped.
SHELL = ("/bin/zsh -c source /tmp/snapshot.sh 2>/dev/null || true && eval 'one-conv live send @lead '\"'\"'done'\"'\"'"
         " --yes' < /dev/null && pwd -P >| /tmp/claude-1-cwd")
COMMAND = "one-conv live send @lead 'done' --yes"


def _call(tool_id, command, name="Bash"):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": tool_id, "name": name, "input": {"command": command}}]}}


def _result(tool_id):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": ""}]}}


def _lines(*entries):
    return [json.dumps(entry).encode() for entry in entries]


def _write(path, *entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    return path


@pytest.fixture
def main_transcript():
    return claude.transcript(SESSION.id, SESSION.cwd)


@pytest.fixture
def subagent_transcript(main_transcript):
    return main_transcript.parent / SESSION.id / "subagents" / "agent-a5fc55.jsonl"


def test_a_bash_call_without_result_is_pending():
    assert claude.pending_commands(_lines(_call("t1", "ls"))) == ["ls"]


def test_a_bash_call_with_its_result_is_done():
    assert claude.pending_commands(_lines(_call("t1", "ls"), _result("t1"))) == []


def test_other_tools_are_not_pending_commands():
    assert claude.pending_commands(_lines(_call("t1", "ls", name="Read"))) == []


def test_pending_call_in_a_subagent_transcript_names_the_subagent(main_transcript, subagent_transcript):
    _write(main_transcript, _call("t0", "git status"), _result("t0"))
    _write(subagent_transcript, _call("t1", COMMAND))
    assert claude.subagent_running(SESSION, SHELL) == "a5fc55"


def test_pending_call_in_the_main_transcript_is_no_subagent(main_transcript, subagent_transcript):
    _write(main_transcript, _call("t0", COMMAND))
    _write(subagent_transcript, _call("t1", "pytest"))
    assert claude.subagent_running(SESSION, SHELL) is None


def test_the_same_pending_command_in_both_counts_as_the_main_conversation(main_transcript, subagent_transcript):
    _write(main_transcript, _call("t0", COMMAND))
    _write(subagent_transcript, _call("t1", COMMAND))
    assert claude.subagent_running(SESSION, SHELL) is None


def test_the_longest_matching_command_wins(main_transcript, subagent_transcript):
    _write(main_transcript, _call("t0", "one-conv live send"))
    _write(subagent_transcript, _call("t1", COMMAND))
    assert claude.subagent_running(SESSION, SHELL) == "a5fc55"


def test_a_subagent_transcript_untouched_for_long_is_ignored(main_transcript, subagent_transcript):
    _write(main_transcript)
    stale = time.time() - claude.RECENT_SECONDS - 60
    os.utime(_write(subagent_transcript, _call("t1", COMMAND)), (stale, stale))
    assert claude.subagent_running(SESSION, SHELL) is None


def test_no_transcript_counts_as_the_main_conversation():
    assert claude.subagent_running(SESSION, SHELL) is None


def test_subagent_caller_matches_the_shell_claude_started(monkeypatch):
    chain = {100: (200, "python3"), 200: (4242, "zsh")}
    monkeypatch.setattr(router, "_process", lambda pid: chain.get(pid, (1, "claude")))
    monkeypatch.setattr(claude, "session_for_pid", lambda pid: SESSION if pid == 4242 else None)
    monkeypatch.setattr(router, "_command_line", lambda pid: f"shell of {pid}")
    monkeypatch.setattr(claude, "subagent_running", lambda session, line: line)
    assert router.subagent_caller(pid=100) == "shell of 200"


def test_subagent_caller_stops_at_a_nearer_harness(monkeypatch):
    chain = {100: (200, "python3"), 200: (4242, "codex")}
    monkeypatch.setattr(router, "_process", lambda pid: chain.get(pid, (1, "claude")))
    monkeypatch.setattr(claude, "session_for_pid", lambda pid: SESSION if pid == 4242 else None)
    assert router.subagent_caller(pid=100) is None


@pytest.mark.parametrize("args", [
    ["whoami"],
    ["send", "@lead", "done", "--yes"],
    ["spawn", "codex", "--brief", "review", "--yes"],
])
def test_live_commands_refuse_a_subagent(monkeypatch, args):
    monkeypatch.setattr(router, "subagent_caller", lambda: "a5fc55")
    monkeypatch.setattr(spawn, "start", lambda *a: pytest.fail("a subagent must not spawn"))
    result = CliRunner().invoke(build_live_group(["one-conv"]), args)
    assert "Claude Code subagent a5fc55" in result.output


def test_the_refusal_names_the_fix(monkeypatch):
    monkeypatch.setattr(router, "subagent_caller", lambda: "a5fc55")
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["whoami"])
    assert "one-conv live spawn claude --brief-file BRIEF --yes" in result.output
