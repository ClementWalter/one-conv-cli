"""`one-conv live attach`: which tmux pane holds a session, from the pane list and the process tree."""

import json

import pytest
from click.testing import CliRunner

from one_conv.live import attach, router, spawn
from one_conv.live.cli import build_live_group
from one_conv.live.attach import Pane, Proc
from one_conv.live.model import LiveSession

CODEX_ID = "01a20e30-c6a9-76d3-b309-76034733a500"
PANES_OUTPUT = "codex-staking\t0\t0\t%0\t100\nomp-staking\t1\t2\t%1\t200\nbroken line\n"
PANES = attach.parse_panes(PANES_OUTPUT)
# Two panes: codex TUI under a shell in pane 100, omp straight in pane 200; the codex daemon and a
# stray claude outside tmux.
PROCS = attach.parse_procs("""
  100     1 ttys001  -zsh
  101   100 ttys001  codex resume 01a20e30-c6a9-76d3-b309-76034733a500 -s workspace-write
  102   101 ttys001  /bin/sh -c git status
  200     1 ttys003  /opt/homebrew/bin/omp
  300     1 ??       /Users/me/.codex/bin/codex app-server --listen unix://
  400     1 ttys004  claude
  401   400 ttys004  codex
""")
# Agents outside tmux: in an iTerm2 tab, in Claude Code's background daemon, in Terminal.app, over ssh on
# Linux, in a tty with no known app, and with no terminal at all.
HOSTED = attach.parse_procs("""
  10     1 ??       /Applications/iTerm.app/Contents/MacOS/iTerm2
  11    10 ??       /Users/me/Library/Application Support/iTerm2/iTermServer-3.7.9 /Users/me/socket
  12    11 ttys002  /usr/bin/login -fpl me /Applications/iTerm.app/Contents/MacOS/ShellLauncher
  13    12 ttys002  -zsh
  14    13 ttys002  claude
  20     1 ??       /Users/me/.local/bin/claude daemon run --json-path /Users/me/.claude/daemon.json
  21    20 ??       claude bg-pty-host --bg-pty-host /tmp/cc/spare.pty.sock 200 50
  22    21 ttys021  claude bg-spare --bg-spare /tmp/cc/spare.claim.sock
  30     1 ??       /System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal
  31    30 ttys005  -zsh
  32    31 ttys005  codex
  40     1 ?        sshd: me [priv]
  41    40 pts/3    -bash
  42    41 pts/3    claude
  50     1 ttys009  claude
  60     1 ??       claude -p
""")


@pytest.mark.parametrize(("pid", "expected"), [
    (100, "codex-staking:0.0"),
    (101, "codex-staking:0.0"),
    (102, "codex-staking:0.0"),
    (200, "omp-staking:1.2"),
    (300, None),
    (401, None),
    (999, None),
])
def test_pane_of_walks_ancestors_to_a_pane(pid, expected):
    pane = attach.pane_of(pid, PANES, PROCS)
    assert (pane.target if pane else None) == expected


def test_parse_panes_skips_malformed_lines():
    assert [pane.id for pane in PANES] == ["%0", "%1"]


def test_parse_procs_keeps_arguments():
    assert PROCS[101].args == f"codex resume {CODEX_ID} -s workspace-write"


@pytest.mark.parametrize(("pid", "tty"), [(101, "ttys001"), (300, ""), (40, ""), (42, "pts/3")])
def test_parse_procs_reads_the_tty(pid, tty):
    assert {**PROCS, **HOSTED}[pid].tty == tty


@pytest.mark.parametrize(("pid", "expected"), [
    pytest.param(14, "iTerm2 ttys002", id="iTerm2 tab"),
    pytest.param(22, "claude background", id="Claude Code daemon"),
    pytest.param(32, "Terminal ttys005", id="Terminal.app"),
    pytest.param(42, "ssh pts/3", id="ssh login"),
    pytest.param(50, "ttys009", id="unknown terminal"),
    pytest.param(60, "no terminal", id="headless"),
])
def test_host_of_names_the_nearest_host_and_tty(pid, expected):
    assert attach.host_of(pid, HOSTED) == expected


@pytest.mark.parametrize(("session", "expected"), [
    pytest.param(LiveSession("omp", "o1", pid=200), "tmux omp-staking:1.2", id="pane"),
    pytest.param(LiveSession("claude", "c1", pid=14), "iTerm2 ttys002", id="outside tmux"),
    pytest.param(LiveSession("claude", "c1", pid=12345), "-", id="process gone"),
    pytest.param(LiveSession("codex", "other"), "-", id="no pid and no pane"),
])
def test_snapshot_where(session, expected):
    snapshot = attach.Snapshot(PANES, {**PROCS, **HOSTED}, {}, {"codex": [101]})
    assert snapshot.where(session) == expected


def test_snapshot_where_counts_ambiguous_panes():
    panes = [*PANES, Pane("codex-two", 0, 0, "%3", 500)]
    procs = {**PROCS, 500: Proc(500, 1, "-zsh"), 501: Proc(501, 500, "codex")}
    snapshot = attach.Snapshot(panes, procs, {101: "/work/app", 501: "/work/app"}, {"codex": [101, 501]})
    assert snapshot.where(LiveSession("codex", "other", cwd="/work/app")) == "tmux (2 panes)"


@pytest.mark.parametrize(("pid", "binary"), [(101, "codex"), (200, "omp"), (300, "codex"), (100, "-zsh")])
def test_proc_binary_is_the_executable_name(pid, binary):
    assert PROCS[pid].binary == binary


def test_codex_candidates_are_in_a_pane_and_not_the_daemon():
    assert attach.tui_candidates(LiveSession("codex", ""), PANES, PROCS) == [101]


@pytest.mark.parametrize(("session", "cwds", "expected"), [
    pytest.param(LiveSession("omp", "o1", pid=200), {}, ["omp-staking:1.2"], id="reported pid"),
    pytest.param(LiveSession("claude", "c1", pid=400), {}, [], id="pid outside tmux"),
    pytest.param(LiveSession("claude", "c1", pid=12345), {}, [], id="pid gone"),
    pytest.param(LiveSession("codex", CODEX_ID), {}, ["codex-staking:0.0"], id="thread id in arguments"),
    pytest.param(LiveSession("codex", "other", cwd="/work/app"), {101: "/work/app"}, ["codex-staking:0.0"],
                 id="same folder"),
    pytest.param(LiveSession("codex", "other", cwd="/work/app"), {101: "/work/elsewhere"}, [], id="other folder"),
    pytest.param(LiveSession("codex", "other"), {101: "/work/app"}, [], id="no folder known"),
])
def test_locate(session, cwds, expected):
    candidates = attach.tui_candidates(session, PANES, PROCS)
    assert [pane.target for pane in attach.locate(session, PANES, PROCS, cwds, candidates)] == expected


def test_locate_lists_every_pane_of_an_ambiguous_folder():
    panes = [*PANES, Pane("codex-two", 0, 0, "%3", 500)]
    procs = {**PROCS, 500: Proc(500, 1, "-zsh"), 501: Proc(501, 500, "codex")}
    session = LiveSession("codex", "other", cwd="/work/app")
    candidates = attach.tui_candidates(session, panes, procs)
    found = attach.locate(session, panes, procs, {101: "/work/app", 501: "/work/app"}, candidates)
    assert [pane.target for pane in found] == ["codex-staking:0.0", "codex-two:0.0"]


@pytest.mark.parametrize(("inside", "expected"), [
    (False, ["tmux", "attach-session", "-t", "=omp-staking"]),
    (True, ["tmux", "switch-client", "-t", "=omp-staking"]),
])
def test_attach_joins_the_pane_session(inside, expected):
    assert attach.attach_argv(PANES[1], inside)[-1] == expected


def test_attach_focuses_the_pane_first():
    assert attach.attach_argv(PANES[1], False)[:2] == [["tmux", "select-window", "-t", "%1"],
                                                      ["tmux", "select-pane", "-t", "%1"]]


def test_find_pane_without_tmux_server_says_so(monkeypatch):
    monkeypatch.setattr(attach, "list_panes", lambda: [])
    monkeypatch.setattr(attach, "list_procs", lambda: PROCS)
    with pytest.raises(attach.AttachError, match="no tmux server"):
        attach.find_pane(LiveSession("codex", CODEX_ID))


def test_find_pane_names_the_terminal_an_agent_runs_in(monkeypatch):
    monkeypatch.setattr(attach, "list_panes", lambda: PANES)
    monkeypatch.setattr(attach, "list_procs", lambda: {**PROCS, **HOSTED})
    with pytest.raises(attach.AttachError, match="runs in iTerm2 ttys002, not in a tmux pane"):
        attach.find_pane(LiveSession("claude", "c1", pid=14))


def test_find_pane_of_a_gone_process_says_so(monkeypatch):
    monkeypatch.setattr(attach, "list_panes", lambda: PANES)
    monkeypatch.setattr(attach, "list_procs", lambda: PROCS)
    with pytest.raises(attach.AttachError, match="is gone"):
        attach.find_pane(LiveSession("claude", "c1", pid=12345))


def test_find_pane_outside_tmux_says_how_to_start_under_tmux(monkeypatch):
    monkeypatch.setattr(attach, "list_panes", lambda: PANES)
    monkeypatch.setattr(attach, "list_procs", lambda: PROCS)
    with pytest.raises(attach.AttachError, match="tmux new -s"):
        attach.find_pane(LiveSession("claude", "c1", pid=400))


def test_find_pane_falls_back_to_the_spawned_tmux_session(monkeypatch):
    monkeypatch.setattr(attach, "list_panes", lambda: PANES)
    monkeypatch.setattr(attach, "list_procs", lambda: PROCS)
    spawn.record(spawn.Spawned("omp-staking", "codex", "/work/app", address="codex:spawned"))
    assert attach.find_pane(LiveSession("codex", "spawned")).target == "omp-staking:1.2"


def test_attach_to_a_relay_only_node_says_there_is_no_shell_route():
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["attach", f"studio/codex:{CODEX_ID}", "--print"])
    assert "carries messages, not a terminal" in result.output


@pytest.fixture
def listed(monkeypatch):
    """`live ls` over one tmux agent and one in an iTerm2 tab."""
    sessions = [LiveSession("omp", "o1", pid=200, title="in tmux"), LiveSession("claude", "c1", pid=14, title="in iTerm")]
    monkeypatch.setattr(router, "list_all", lambda harness=None: sessions)
    monkeypatch.setattr(attach, "list_panes", lambda: PANES)
    monkeypatch.setattr(attach, "list_procs", lambda: {**PROCS, **HOSTED})
    return build_live_group(["one-conv"])


def test_ls_prints_a_header(listed):
    assert CliRunner().invoke(listed, ["ls"]).output.splitlines()[0].split() == \
        ["ADDRESS", "STATUS", "DELIVERY", "WHERE", "TITLE"]


def test_ls_shows_where_an_agent_outside_tmux_runs(listed):
    assert "iTerm2 ttys002" in CliRunner().invoke(listed, ["ls"]).output.splitlines()[2]


def test_ls_json_carries_where(listed):
    assert [row["where"] for row in json.loads(CliRunner().invoke(listed, ["ls", "--json"]).output)] == \
        ["tmux omp-staking:1.2", "iTerm2 ttys002"]


def test_ls_json_keeps_tmux_for_the_attachable_pane_only(listed):
    assert [row["tmux"] for row in json.loads(CliRunner().invoke(listed, ["ls", "--json"]).output)] == \
        ["omp-staking:1.2", None]
