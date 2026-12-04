"""A message to a Codex TUI in a known tmux pane is typed into its composer, which steers a running turn."""

import subprocess

import pytest

from one_conv.live import attach, codex, spawn
from one_conv.live.model import LiveSession

THREAD = "01a2416f-f453-7853-8bdb-71b2cb91b194"
SESSION = LiveSession("codex", THREAD, "/w", status="loaded")
WORKING = """• Ran sleep 25
• Working (1m 38s • esc to interrupt)
› Ask Codex to do anything
  ← for agents · ? for shortcuts"""
APPROVAL = """  Would you like to run the following command?
› 1. Yes, proceed (y)
  3. No, and tell Codex what to do differently (esc)
  Press enter to confirm or esc to cancel"""
DRAFT = """› half-typed draft
  tab to queue message"""


@pytest.fixture
def tmux(monkeypatch):
    """Records tmux calls; the pane shows `tmux.screen`."""
    calls = []

    def run(*args, stdin=None):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, run.screen if args[0] == "capture-pane" else "", "")
    run.screen = WORKING
    run.calls = calls
    monkeypatch.setattr(codex, "_tmux", run)
    return run


def _sent(tmux):
    return [call[0] for call in tmux.calls if call[0] != "capture-pane"]


def test_steer_pastes_bracketed_then_submits(tmux):
    codex.steer("lstdocs-codex:0.0", "hello", sleep=lambda s: None)
    assert _sent(tmux) == ["load-buffer", "paste-buffer", "send-keys"]


def test_steer_pastes_with_brackets_so_newlines_stay_in_the_draft(tmux):
    codex.steer("lstdocs-codex:0.0", "line 1\nline 2", sleep=lambda s: None)
    assert "-p" in next(call for call in tmux.calls if call[0] == "paste-buffer")


def test_steer_waits_before_enter(tmux):
    waits = []
    codex.steer("lstdocs-codex:0.0", "hello", sleep=waits.append)
    assert waits == [codex.PASTE_SETTLE_SECONDS]


@pytest.mark.parametrize("screen", [APPROVAL, DRAFT], ids=["approval-prompt", "draft-in-composer"])
def test_steer_types_nothing_unless_the_composer_is_empty(tmux, screen):
    tmux.screen = screen
    codex.steer("lstdocs-codex:0.0", "hello", sleep=lambda s: None)
    assert _sent(tmux) == []


@pytest.mark.parametrize(("screen", "steered"), [(WORKING, True), (APPROVAL, False)])
def test_steer_reports_whether_it_typed(tmux, screen, steered):
    tmux.screen = screen
    assert codex.steer("lstdocs-codex:0.0", "hello", sleep=lambda s: None) is steered


def test_deliver_steers_a_tui_in_a_known_pane(monkeypatch):
    monkeypatch.setattr(attach, "exact_pane", lambda session: attach.Pane("lstdocs-codex", 0, 0, "%1", 42))
    monkeypatch.setattr(codex, "steer", lambda target, text: target == "lstdocs-codex:0.0")
    assert codex.deliver(SESSION, "hello") == "delivered to its composer"


def test_deliver_queues_when_the_composer_is_not_ready(monkeypatch):
    monkeypatch.setattr(attach, "exact_pane", lambda session: attach.Pane("lstdocs-codex", 0, 0, "%1", 42))
    monkeypatch.setattr(codex, "steer", lambda target, text: False)
    queued = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: queued.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    codex.deliver(SESSION, "hello")
    assert queued[0][:2] == ["codex", "queue"]


def _snapshot(monkeypatch, args):
    """One codex TUI, pid 42, in pane lstdocs-codex:0.0, started with `args`."""
    pane = attach.Pane("lstdocs-codex", 0, 0, "%1", 40)
    procs = {40: attach.Proc(40, 1, "zsh"), 42: attach.Proc(42, 40, args)}
    monkeypatch.setattr(attach, "list_panes", lambda: [pane])
    monkeypatch.setattr(attach, "list_procs", lambda: procs)
    monkeypatch.setattr(attach, "cwds_of", lambda pids: {42: "/w"})


def test_exact_pane_by_thread_id_in_the_arguments(monkeypatch):
    _snapshot(monkeypatch, f"codex resume {THREAD}")
    assert attach.exact_pane(SESSION).target == "lstdocs-codex:0.0"


def test_exact_pane_by_spawn_record(monkeypatch):
    _snapshot(monkeypatch, "codex brief")
    spawn.record(spawn.Spawned("lstdocs-codex", "codex", "/w", SESSION.address))
    assert attach.exact_pane(SESSION).target == "lstdocs-codex:0.0"


def test_exact_pane_never_guesses_from_the_folder(monkeypatch):
    _snapshot(monkeypatch, "codex brief")
    assert attach.exact_pane(SESSION) is None
