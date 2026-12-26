"""Whether an agent stopped for want of credit: what each harness writes, or shows, when it refuses a turn."""

import json

import pytest

from one_conv.live import spent

CLAUDE_IDLE = "✻ Baked for 19s\n❯ \n⏵⏵ auto mode on (shift+tab to cycle)"
CLAUDE_BUSY = "✢ Forming… (36s)\n❯ \n⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt"


def refusal(kind="five_hour", status="rejected"):
    return {"type": "assistant", "error": "rate_limit",
            "quotaLimits": {"status": status, "resetsAt": 1_800_000_000, "rateLimitType": kind}}


def finished(error=None):
    return {"payload": {"type": "task_complete", "error": error}}


USED_UP = {"codex_error_info": "usage_limit_exceeded"}
ANSWER = {"type": "assistant", "message": {"content": []}}
SIDE = ANSWER | {"isSidechain": True}
STARTED = {"payload": {"type": "task_started"}}


def omp(reason, message=""):
    return {"type": "message", "message": {"role": "assistant", "stopReason": reason, "errorMessage": message}}


@pytest.mark.parametrize(("harness", "events", "found"), [
    ("claude", [ANSWER, refusal()], spent.Spent(1_800_000_000)),
    ("claude", [refusal(), SIDE], spent.Spent(1_800_000_000)),
    ("claude", [refusal("seven_day_opus")], spent.Spent(1_800_000_000, True)),
    ("claude", [refusal(), ANSWER], None),
    ("claude", [refusal(status="allowed")], None),
    ("claude", [], None),
    ("codex", [finished(USED_UP)], spent.Spent()),
    ("codex", [finished(USED_UP), STARTED], None),
    ("codex", [finished(USED_UP), finished()], None),
    ("codex", [finished({"codex_error_info": "other"})], None),
    ("omp", [omp("error", "Spend limit exceeded")], spent.Spent()),
    ("omp", [omp("error", "socket closed")], None),
    ("omp", [omp("error", "Spend limit exceeded"), omp("stop")], None),
], ids=["claude", "claude, a subagent after", "one model of claude", "claude went on", "claude allowed", "claude never answered",
        "codex", "codex, a turn after", "codex went on", "codex, another error", "omp", "omp, another error", "omp went on"])
def test_a_transcript_tells_a_refused_turn(tmp_path, monkeypatch, harness, events, found):
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(event) + "\n" for event in events))
    monkeypatch.setattr(spent, "transcript", lambda address: path)
    assert spent.of(harness, f"{harness}:x", CLAUDE_IDLE) == found


def test_a_line_half_written_is_skipped(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    path.write_text(json.dumps(refusal()) + '\n{"type": "assistant", "mess')
    monkeypatch.setattr(spent, "transcript", lambda address: path)
    assert spent.of("claude", "claude:x", CLAUDE_IDLE) == spent.Spent(1_800_000_000)


def test_a_running_turn_has_credit(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    path.write_text(json.dumps(refusal()) + "\n")
    monkeypatch.setattr(spent, "transcript", lambda address: path)
    assert spent.of("claude", "claude:x", CLAUDE_BUSY) is None


def test_an_agent_without_a_transcript_is_not_judged():
    assert spent.of("claude", "claude:unknown", CLAUDE_IDLE) is None


@pytest.mark.parametrize(("harness", "screen", "found"), [
    ("cursor", "You've hit your usage limit\n\n→ Add a follow-up", spent.Spent()),
    ("cursor", "Done.\n\n→ Add a follow-up", None),
    ("agy", "Individual quota reached. Resets in 3h.\n>", spent.Spent()),
    ("agy", "Done.\n>", None),
])
def test_a_screen_tells_where_no_transcript_does(harness, screen, found):
    assert spent.of(harness, f"{harness}:x", screen) == found
