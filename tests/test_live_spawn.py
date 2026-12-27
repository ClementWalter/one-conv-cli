"""`one-conv live spawn`: the harness command, the reply header, the tmux name and the wait for registration."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from click.testing import CliRunner

from one_conv.live import agy, router, spawn
from one_conv.live.cli import build_live_group
from one_conv.live.model import LiveSession

SENDER = LiveSession("claude", "c1")


@pytest.fixture
def started(monkeypatch):
    """Records tmux starts instead of running them; sessions appear once started."""
    calls = []
    monkeypatch.setattr(spawn, "start", lambda name, cwd, command: calls.append((name, cwd, command)))
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: bool(calls))
    monkeypatch.setattr(router, "whoami", lambda *a, **kw: SENDER)
    return calls


def _sessions(monkeypatch, harness, rows):
    monkeypatch.setattr(router.ADAPTERS[harness], "list_sessions", rows)


def test_claude_launch_preapproves_only_one_conv_tools():
    argv = spawn.launch("claude", "brief", "/w", []).argv
    assert argv[argv.index("--allowedTools") + 1].split(",") == [f"mcp__one-conv__{t}" for t in spawn.TOOLS]


def test_claude_launch_ends_with_the_brief_after_double_dash():
    assert spawn.launch("claude", "-starts with a dash", "/w", []).argv[-2:] == ["--", "-starts with a dash"]


def test_codex_launch_approves_send_message():
    assert 'mcp_servers.one-conv.tools.send_message.approval_mode="approve"' in spawn.launch(
        "codex", "brief", "/w", []).argv


def test_codex_launch_trusts_the_working_folder():
    assert 'projects={"/w"={trust_level="trusted"}}' in spawn.launch("codex", "brief", "/w", []).argv


def test_cursor_launch_trusts_the_workspace_without_running_everything():
    assert spawn.launch("cursor", "brief", "/w", []).argv == ["agent", "--trust", "brief"]


def test_harness_arguments_come_before_the_brief():
    assert spawn.launch("cursor", "brief", "/w", ["--model", "opus"]).argv == ["agent", "--model", "opus", "--trust", "brief"]


def test_omp_launch_keeps_the_brief_off_its_command_line():
    assert spawn.launch("omp", "brief", "/w", []).argv == ["omp"]


def test_omp_launch_holds_the_brief_for_its_inbox():
    assert spawn.launch("omp", "brief", "/w", []).inbox_brief == "brief"


def test_claude_launch_holds_no_inbox_brief():
    assert spawn.launch("claude", "brief", "/w", []).inbox_brief == ""


@pytest.mark.parametrize(("harness", "mode", "flags"), [
    ("claude", "auto", ["--permission-mode", "auto"]),
    ("claude", "yolo", ["--dangerously-skip-permissions"]),
    ("codex", "auto", ["--approve-for-me"]),
    ("codex", "yolo", ["--dangerously-bypass-approvals-and-sandbox"]),
    ("cursor", "auto", ["--auto-review"]),
    ("cursor", "yolo", ["--yolo"]),
    ("omp", "yolo", ["--approval-mode", "yolo"]),
])
def test_mode_flags_follow_the_harness_name(harness, mode, flags):
    assert spawn.launch(harness, "brief", "/w", [], mode).argv[1:1 + len(flags)] == flags


def test_ask_mode_adds_no_flags():
    assert spawn.launch("omp", "brief", "/w", [], "ask").argv == ["omp"]


def test_mode_flags_come_before_harness_arguments():
    assert spawn.launch("omp", "brief", "/w", ["--model", "opus"], "yolo").argv == [
        "omp", "--approval-mode", "yolo", "--model", "opus"]


def test_agy_auto_mode_uses_its_mode_flag():
    assert spawn.mode_flags("agy", "auto") == ["--mode", "auto"]


def test_omp_has_no_auto_mode():
    with pytest.raises(ValueError, match="omp has no auto mode"):
        spawn.mode_flags("omp", "auto")


def test_spawn_dry_run_shows_the_mode_flag(started, accepted):
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "claude", "--mode", "yolo", "--brief", "b"])
    assert "\n  claude --dangerously-skip-permissions " in result.output


def test_spawn_refuses_claude_in_yolo_mode_where_the_user_never_accepted_it(started):
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "claude", "--mode", "yolo", "--brief", "b", "--yes"])
    assert result.output.startswith("Error: Claude Code was never allowed to run with --dangerously-skip-permissions on this machine")


def test_a_refused_spawn_starts_nothing(started):
    CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "claude", "--mode", "yolo", "--brief", "b", "--yes"])
    assert started == []


def test_a_spawn_preview_refuses_too(started):
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "claude", "--mode", "yolo", "--brief", "b"])
    assert "would start" not in result.output


def test_a_flag_passed_to_the_harness_itself_is_refused_like_the_mode(started):
    result = CliRunner().invoke(build_live_group(["one-conv"]),
                                ["spawn", "claude", "--brief", "b", "--yes", "--", "--dangerously-skip-permissions"])
    assert result.exit_code == 1


def test_spawn_refuses_a_mode_the_harness_lacks(started):
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "omp", "--mode", "auto", "--brief", "b"])
    assert "omp has no auto mode" in result.output


def test_agy_launch_passes_its_language_server_token(monkeypatch):
    monkeypatch.setattr(agy, "launch_command", lambda args: (["agy", "--csrf_token=t", *args], {agy.TOKEN_ENV: "t"}))
    assert spawn.launch("agy", "brief", "/w", []).env == {agy.TOKEN_ENV: "t"}


@pytest.mark.parametrize("mode", ["auto", "yolo"])
def test_an_agy_nobody_watches_is_told_to_use_the_tools(mode):
    command = spawn.launch("agy", "brief", "/w", [], mode)
    assert command.argv[-1] == f"brief\n\n{spawn.AGY_UNWATCHED.format(scratch=command.scratch)}"


def test_an_agy_whose_user_answers_gets_its_brief_alone():
    assert spawn.launch("agy", "brief", "/w", [], "ask").argv[-1] == "brief"


def test_brief_is_headed_by_the_sender_address():
    assert spawn.with_reply_path("do it", SENDER).startswith("You were started by claude:c1")


def test_brief_from_the_user_has_no_header():
    assert spawn.with_reply_path("do it", None) == "do it"


def test_brief_from_an_unidentified_sender_has_no_header():
    assert spawn.with_reply_path("do it", LiveSession("cursor", "?unknown")) == "do it"


def test_tmux_name_is_harness_and_folder():
    assert spawn.tmux_name("codex", "/w/review.pr-632", lambda name: False) == "codex-review-pr-632"


def test_tmux_name_is_numbered_when_taken():
    assert spawn.tmux_name("codex", "/w/review", lambda name: name == "codex-review") == "codex-review-2"


def test_wait_returns_the_new_session_in_the_folder(tmp_path):
    rows = [LiveSession("codex", "old", str(tmp_path)), LiveSession("codex", "new", str(tmp_path))]
    assert spawn.wait_for(lambda: rows, {"old"}, str(tmp_path), 5, lambda: True).id == "new"


def test_wait_ignores_a_new_session_in_another_folder(tmp_path):
    clock = iter([0, 0, 10]).__next__
    rows = [LiveSession("codex", "new", "/elsewhere")]
    assert spawn.wait_for(lambda: rows, set(), str(tmp_path), 5, lambda: True, sleep=lambda s: None,
                          clock=clock) is None


def test_wait_matches_the_folder_through_a_symlink(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    rows = [LiveSession("claude", "new", str(tmp_path / "real"))]
    assert spawn.wait_for(lambda: rows, set(), str(tmp_path / "link"), 5, lambda: True).id == "new"


def test_wait_stops_once_the_pane_is_gone(tmp_path):
    assert spawn.wait_for(lambda: [], set(), str(tmp_path), 60, lambda: False, sleep=lambda s: None) is None


def test_wait_polls_while_the_agent_has_not_registered(tmp_path):
    polls = []
    clock = iter([0, 0, 10]).__next__
    spawn.wait_for(lambda: [], set(), str(tmp_path), 5, lambda: True, sleep=lambda s: None, clock=clock,
                   on_poll=lambda: polls.append(1))
    assert polls == [1]


CODEX_HOOKS_SCREEN = """  Hooks need review
  1 hook is new or changed.
  Hooks can run outside the sandbox after you trust them.
› 1. Review hooks
  2. Trust all and continue
  3. Continue without trusting (hooks won't run)
  enter confirm · esc skip"""


@pytest.fixture
def keys(monkeypatch):
    """Records the keys sent to tmux sessions."""
    sent = []
    monkeypatch.setattr(spawn, "_tmux", lambda *args: sent.append(args) or subprocess.CompletedProcess(args, 0, "", ""))
    return sent


def test_codex_hooks_prompt_is_answered_without_trusting(monkeypatch, keys):
    monkeypatch.setattr(spawn, "screen", lambda name, lines=15: CODEX_HOOKS_SCREEN)
    spawn.prompt_answerer("codex-w", "codex")()
    assert keys == [("send-keys", "-t", "=codex-w:", "3")]


def test_codex_hooks_prompt_is_answered_once(monkeypatch, keys):
    monkeypatch.setattr(spawn, "screen", lambda name, lines=15: CODEX_HOOKS_SCREEN)
    answer = spawn.prompt_answerer("codex-w", "codex")
    answer()
    answer()
    assert len(keys) == 1


@pytest.mark.parametrize(("harness", "shown"), [
    ("codex", "› Ask Codex to do anything"),
    ("omp", CODEX_HOOKS_SCREEN),
])
def test_no_keys_without_a_known_prompt(monkeypatch, keys, harness, shown):
    monkeypatch.setattr(spawn, "screen", lambda name, lines=15: shown)
    spawn.prompt_answerer("agent-w", harness)()
    assert keys == []


def test_tmux_start_gives_no_shell_the_brief_to_read(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setattr(spawn.shutil, "which", lambda name, path=None: None)
    spawn.start("s", "/w", spawn.Launch(["codex", "a b; rm -rf ~"], {}))
    assert calls[0][-6:] == [*spawn.HOLDER, "codex", "a b; rm -rf ~"]


def test_cli_without_yes_only_prints_the_command(started, tmp_path):
    result = CliRunner().invoke(build_live_group(["one-conv"]),
                                ["spawn", "cursor", "--cwd", str(tmp_path), "--brief", "review"])
    assert (result.exit_code, started) == (0, [])


def test_cli_requires_a_brief(started, tmp_path):
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "cursor", "--cwd", str(tmp_path), "--yes"])
    assert result.exit_code == 2


def test_cli_prints_the_registered_address(started, monkeypatch, tmp_path):
    _sessions(monkeypatch, "cursor", lambda: [LiveSession("cursor", "k9", str(tmp_path))] if started else [])
    result = CliRunner().invoke(build_live_group(["one-conv"]),
                                ["spawn", "cursor", "--cwd", str(tmp_path), "--brief", "review", "--yes"])
    assert result.output.startswith(f"started cursor:k9 in tmux session cursor-{tmp_path.name}")


def test_cli_passes_arguments_after_double_dash_to_the_harness(started, monkeypatch, tmp_path):
    _sessions(monkeypatch, "omp", lambda: [LiveSession("omp", "o9", str(tmp_path))] if started else [])
    CliRunner().invoke(build_live_group(["one-conv"]),
                       ["spawn", "omp", "--cwd", str(tmp_path), "--brief", "go", "--yes", "--", "--model", "opus"])
    assert started[0][2].argv[1:3] == ["--model", "opus"]


@pytest.fixture
def omp_inbox(started, monkeypatch, tmp_path):
    """A spawned omp that registers; returns what reached its inbox."""
    delivered = []
    _sessions(monkeypatch, "omp", lambda: [LiveSession("omp", "o9", str(tmp_path))] if started else [])
    monkeypatch.setattr(router.ADAPTERS["omp"], "deliver", lambda session, text: delivered.append((session.id, text)))
    CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "omp", "--cwd", str(tmp_path), "--brief", "review", "--yes"])
    return delivered


def test_cli_sends_omp_its_brief_through_the_inbox(omp_inbox):
    assert omp_inbox == [("o9", spawn.with_reply_path("review", SENDER))]


def test_cli_dry_run_says_omp_gets_its_brief_by_inbox(started, tmp_path):
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "omp", "--cwd", str(tmp_path), "--brief", "b"])
    assert "brief through its inbox" in result.output


def test_cli_shows_the_screen_when_the_agent_does_not_register(started, monkeypatch, tmp_path):
    _sessions(monkeypatch, "claude", lambda: [])
    monkeypatch.setattr(spawn, "screen", lambda name: "Is this a project you trust?")
    result = CliRunner().invoke(build_live_group(["one-conv"]), [
        "spawn", "claude", "--cwd", str(tmp_path), "--brief", "go", "--yes", "--timeout", "0"])
    assert "Is this a project you trust?" in result.output


def test_spawn_records_the_registered_agent(started, monkeypatch, tmp_path):
    _sessions(monkeypatch, "cursor", lambda: [LiveSession("cursor", "k9", str(tmp_path))] if started else [])
    CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "cursor", "--cwd", str(tmp_path), "--brief", "b", "--yes"])
    assert spawn.load_registry()[f"cursor-{tmp_path.name}"].address == "cursor:k9"


def test_spawn_records_an_agent_that_never_registers(started, monkeypatch, tmp_path):
    _sessions(monkeypatch, "claude", lambda: [])
    monkeypatch.setattr(spawn, "screen", lambda name: "trust this folder?")
    CliRunner().invoke(build_live_group(["one-conv"]),
                       ["spawn", "claude", "--cwd", str(tmp_path), "--brief", "b", "--timeout", "0", "--yes"])
    assert f"claude-{tmp_path.name}" in spawn.load_registry()


@pytest.fixture
def spawned():
    """Two recorded agents, both still running in tmux."""
    spawn.record(spawn.Spawned("codex-review", "codex", "/w/review", "codex:019a0c5e-aaaa", "claude:c1", 1.0))
    spawn.record(spawn.Spawned("claude-docs", "claude", "/w/docs", "claude:4f1a-bbbb", "claude:c1", 2.0))
    return spawn.load_registry()


@pytest.fixture
def killed(monkeypatch):
    """Records tmux kill-session calls; every recorded session is running."""
    calls = []
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: name not in calls)

    def tmux(*args):
        calls.append(args[-1].lstrip("="))
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(spawn, "_tmux", tmux)
    monkeypatch.setattr(router, "resolve", lambda target: (_ for _ in ()).throw(router.LiveError("gone")))
    return calls


def test_find_by_tmux_session(spawned):
    assert [row.address for row in spawn.find("claude-docs", spawned, None)] == ["claude:4f1a-bbbb"]


def test_find_by_resolved_address(spawned):
    assert [row.tmux for row in spawn.find("@reviewer", spawned, "codex:019a0c5e-aaaa")] == ["codex-review"]


def test_find_by_id_prefix_once_the_session_left_live_ls(spawned):
    assert [row.tmux for row in spawn.find("codex:019a", spawned, None)] == ["codex-review"]


def test_find_ignores_sessions_spawn_did_not_start(spawned):
    assert spawn.find("claude:9999", spawned, "claude:9999-cccc") == []


def test_stop_kills_the_tmux_session(spawned, killed):
    CliRunner().invoke(build_live_group(["one-conv"]), ["stop", "codex:019a", "--yes"])
    assert killed == ["codex-review"]


def test_stop_forgets_the_agent(spawned, killed):
    CliRunner().invoke(build_live_group(["one-conv"]), ["stop", "codex:019a", "--yes"])
    assert list(spawn.load_registry()) == ["claude-docs"]


def test_stop_without_yes_kills_nothing(spawned, killed):
    CliRunner().invoke(build_live_group(["one-conv"]), ["stop", "codex:019a"])
    assert killed == []


def test_stop_refuses_a_session_spawn_did_not_start(spawned, killed):
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["stop", "claude:9999", "--yes"])
    assert "was not started by `live spawn`" in result.output


def test_stop_all_kills_every_spawned_agent(spawned, killed):
    CliRunner().invoke(build_live_group(["one-conv"]), ["stop", "--all", "--yes"])
    assert sorted(killed) == ["claude-docs", "codex-review"]


def test_stop_without_target_lists_spawned_agents(spawned, killed):
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["stop", "--json"])
    assert [row["tmux"] for row in json.loads(result.output)] == ["codex-review", "claude-docs"]


def test_stop_reports_an_agent_that_already_ended(spawned, monkeypatch, killed):
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: False)
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["stop", "claude-docs", "--yes"])
    assert result.output.startswith("already ended claude:4f1a-bbbb")


def test_registry_reads_rows_from_older_spawners():
    spawn.registry_path().parent.mkdir(parents=True, exist_ok=True)
    spawn.registry_path().write_text(json.dumps({"oneconv-codex-4e": {
        "tmux": "oneconv-codex-4e", "harness": "codex", "cwd": "/w", "address": "codex:01a1",
        "attach": "tmux attach -t oneconv-codex-4e", "active_at": 1.0}}))
    assert spawn.load_registry()["oneconv-codex-4e"].address == "codex:01a1"


@pytest.fixture
def claude_json(tmp_path):
    return tmp_path / "claude.json"


def test_prepare_claude_marks_onboarding_done(claude_json):
    spawn.prepare_claude("/w", claude_json)
    assert json.loads(claude_json.read_text())["hasCompletedOnboarding"] is True


def test_prepare_claude_sets_a_theme_when_none(claude_json):
    spawn.prepare_claude("/w", claude_json)
    assert json.loads(claude_json.read_text())["theme"] == "dark"


def test_prepare_claude_keeps_the_users_theme(claude_json):
    claude_json.write_text(json.dumps({"theme": "light"}))
    spawn.prepare_claude("/w", claude_json)
    assert json.loads(claude_json.read_text())["theme"] == "light"


def test_prepare_claude_trusts_the_working_directory(claude_json, tmp_path):
    spawn.prepare_claude(str(tmp_path), claude_json)
    assert json.loads(claude_json.read_text())["projects"][str(tmp_path)]["hasTrustDialogAccepted"] is True


def test_prepare_claude_keeps_other_project_settings(claude_json, tmp_path):
    claude_json.write_text(json.dumps({"projects": {str(tmp_path): {"allowedTools": ["x"]}}}))
    spawn.prepare_claude(str(tmp_path), claude_json)
    assert json.loads(claude_json.read_text())["projects"][str(tmp_path)]["allowedTools"] == ["x"]


def test_prepare_claude_declines_undecided_mcpjson_servers(claude_json, tmp_path):
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"storybook": {}}}))
    spawn.prepare_claude(str(tmp_path), claude_json)
    assert json.loads(claude_json.read_text())["projects"][str(tmp_path)]["disabledMcpjsonServers"] == ["storybook"]


def test_prepare_claude_keeps_an_enabled_mcpjson_server(claude_json, tmp_path):
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"storybook": {}}}))
    claude_json.write_text(json.dumps({"projects": {str(tmp_path): {"enabledMcpjsonServers": ["storybook"]}}}))
    spawn.prepare_claude(str(tmp_path), claude_json)
    assert "disabledMcpjsonServers" not in json.loads(claude_json.read_text())["projects"][str(tmp_path)]


def test_prepare_claude_ignores_an_unreadable_mcpjson(claude_json, tmp_path):
    (tmp_path / ".mcp.json").write_text("{half")
    spawn.prepare_claude(str(tmp_path), claude_json)
    assert "disabledMcpjsonServers" not in json.loads(claude_json.read_text())["projects"][str(tmp_path)]


def test_prepare_claude_leaves_a_ready_config_unchanged(claude_json, tmp_path):
    spawn.prepare_claude(str(tmp_path), claude_json)
    assert spawn.prepare_claude(str(tmp_path), claude_json) is False


def test_prepare_claude_leaves_an_unreadable_config_alone(claude_json):
    claude_json.write_text("{half")
    spawn.prepare_claude("/w", claude_json)
    assert claude_json.read_text() == "{half"


def test_starting_claude_prepares_its_config(monkeypatch, tmp_path):
    monkeypatch.setattr(spawn, "_tmux", lambda *args: subprocess.CompletedProcess(args, 0, "", ""))
    spawn.start("s", str(tmp_path), spawn.Launch(["claude", "--", "brief"], {}))
    assert json.loads(spawn.claude_config_path().read_text())["hasCompletedOnboarding"] is True


def test_starting_codex_leaves_claude_config_alone(monkeypatch, tmp_path):
    monkeypatch.setattr(spawn, "_tmux", lambda *args: subprocess.CompletedProcess(args, 0, "", ""))
    spawn.start("s", str(tmp_path), spawn.Launch(["codex", "brief"], {}))
    assert not spawn.claude_config_path().exists()


def test_spawn_records_the_sessions_running_before_it(started, monkeypatch, tmp_path):
    _sessions(monkeypatch, "codex", lambda: [LiveSession("codex", "old", str(tmp_path))])
    monkeypatch.setattr(spawn, "screen", lambda name: "Review hooks")
    CliRunner().invoke(build_live_group(["one-conv"]),
                       ["spawn", "codex", "--cwd", str(tmp_path), "--brief", "b", "--timeout", "0", "--yes"])
    assert spawn.load_registry()[f"codex-{tmp_path.name}"].before == ["old"]


@pytest.fixture
def held_on_a_prompt(monkeypatch):
    """A codex spawn that timed out on a prompt; once answered, it registered next to an older session."""
    spawn.record(spawn.Spawned("lstdocs-codex", "codex", "/w/docs", "", "claude:c1", 1.0, ["old"]))
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: True)
    monkeypatch.setattr(router, "list_all", lambda harness=None: [
        LiveSession("codex", "old", "/w/docs"), LiveSession("codex", "new", "/w/docs")])


def test_stop_lists_the_address_an_agent_registered_after_spawn_gave_up(held_on_a_prompt):
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["stop", "--json"])
    assert json.loads(result.output)[0]["address"] == "codex:new"


def test_stop_finds_by_address_an_agent_registered_after_spawn_gave_up(held_on_a_prompt, killed):
    CliRunner().invoke(build_live_group(["one-conv"]), ["stop", "codex:new", "--yes"])
    assert killed == ["lstdocs-codex"]


def _unregistered(before):
    return spawn.Spawned("codex-docs", "codex", "/w/docs", "", "", 1.0, before)


@pytest.mark.parametrize(("registry", "sessions"), [
    ({"codex-docs": _unregistered([])}, [LiveSession("codex", "new", "/w/other")]),
    ({"codex-docs": _unregistered(None)}, [LiveSession("codex", "new", "/w/docs")]),
    ({"codex-docs": _unregistered(["new"])}, [LiveSession("codex", "new", "/w/docs")]),
    ({"codex-docs": _unregistered([]),
      "codex-other": spawn.Spawned("codex-other", "codex", "/w/docs", "codex:new", "", 0.5)},
     [LiveSession("codex", "new", "/w/docs")]),
], ids=["other-folder", "older-spawner-row", "running-before", "already-claimed"])
def test_claim_leaves_the_address_empty(monkeypatch, registry, sessions):
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: True)
    spawn.save_registry(registry)
    spawn.claim_addresses(registry, lambda harness: sessions)
    assert registry["codex-docs"].address == ""


def test_claim_saves_the_claimed_address(monkeypatch):
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: True)
    spawn.record(_unregistered([]))
    spawn.claim_addresses(spawn.load_registry(), lambda harness: [LiveSession("codex", "new", "/w/docs")])
    assert spawn.load_registry()["codex-docs"].address == "codex:new"


def test_claim_keeps_a_row_recorded_since_the_registry_was_read(monkeypatch):
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: True)
    spawn.record(_unregistered([]))
    stale = spawn.load_registry()
    spawn.record(spawn.Spawned("claude-late", "claude", "/w", "claude:late"))
    spawn.claim_addresses(stale, lambda harness: [LiveSession("codex", "new", "/w/docs")])
    assert "claude-late" in spawn.load_registry()


def test_claim_leaves_a_session_that_runs_in_another_spawns_pane(monkeypatch):
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: True)
    monkeypatch.setattr(spawn, "other_pane", lambda session, name: True)
    spawn.record(_unregistered([]))
    registry = spawn.load_registry()
    spawn.claim_addresses(registry, lambda harness: [LiveSession("codex", "new", "/w/docs", pid=7)])
    assert registry["codex-docs"].address == ""


def _refusing(taken):
    """A tmux that refuses to start a session whose name is in `taken`, as tmux does, and starts any other."""
    def tmux(*args):
        if args[0] == "set-option":
            return subprocess.CompletedProcess(args, 0, "", "")
        name = args[args.index("-s") + 1]
        if name in taken:
            return subprocess.CompletedProcess(args, 1, "", f"duplicate session: {name}")
        taken.append(name)
        return subprocess.CompletedProcess(args, 0, "", "")
    return tmux


def test_start_names_a_session_tmux_already_runs(monkeypatch):
    monkeypatch.setattr(spawn, "_tmux", _refusing(["codex-docs"]))
    with pytest.raises(spawn.NameTaken):
        spawn.start("codex-docs", "/w", spawn.Launch(["codex"], {}))


def test_a_spawn_whose_name_was_taken_meanwhile_starts_under_the_next_one(monkeypatch):
    monkeypatch.setattr(spawn, "_tmux", _refusing(["codex-docs", "codex-docs-2"]))
    assert spawn.start_free("codex-docs", "/w", spawn.Launch(["codex"], {})) == "codex-docs-3"


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_spawns_started_at_once_under_one_name_all_run(tmp_path):
    base = f"oneconv-test-{uuid.uuid4().hex[:8]}"
    command = spawn.Launch(["sleep", "30"], {})
    try:
        with ThreadPoolExecutor(4) as pool:
            names = list(pool.map(lambda _: spawn.start_free(base, str(tmp_path), command), range(4)))
    finally:
        for name in [base, *(f"{base}-{n}" for n in range(2, 6))]:
            subprocess.run(["tmux", "kill-session", "-t", f"={name}"], check=False, capture_output=True)
    assert sorted(names) == [base, f"{base}-2", f"{base}-3", f"{base}-4"]


def test_agents_recorded_at_once_are_all_kept(monkeypatch):
    load = spawn.load_registry

    def slow_load():
        rows = load()
        time.sleep(0.05)  # widens the gap between reading the file and writing it back
        return rows
    monkeypatch.setattr(spawn, "load_registry", slow_load)
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda n: spawn.record(spawn.Spawned(f"agent-{n}", "claude", "/w")), range(6)))
    assert len(load()) == 6


def test_spawn_reports_the_name_tmux_gave(monkeypatch, tmp_path):
    taken = [f"cursor-{tmp_path.name}"]
    monkeypatch.setattr(spawn, "_tmux", _refusing(taken))
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: False)
    monkeypatch.setattr(router, "whoami", lambda *a, **kw: SENDER)
    _sessions(monkeypatch, "cursor", lambda: [LiveSession("cursor", "k9", str(tmp_path))] if len(taken) > 1 else [])
    result = CliRunner().invoke(build_live_group(["one-conv"]),
                                ["spawn", "cursor", "--cwd", str(tmp_path), "--brief", "b", "--yes", "--json"])
    assert json.loads(result.output)["tmux"] == f"cursor-{tmp_path.name}-2"


def test_spawn_refuses_a_session_name_that_is_taken(monkeypatch, tmp_path):
    monkeypatch.setattr(spawn, "_tmux", _refusing(["review"]))
    monkeypatch.setattr(router, "whoami", lambda *a, **kw: SENDER)
    _sessions(monkeypatch, "cursor", lambda: [])
    result = CliRunner().invoke(build_live_group(["one-conv"]), [
        "spawn", "cursor", "--cwd", str(tmp_path), "--brief", "b", "--session", "review", "--yes"])
    assert "tmux session review exists already" in result.output


def _panes(monkeypatch, panes, parents):
    """tmux panes as {pane pid: session name} and the process tree as {pid: parent pid}."""
    listing = "".join(f"{pid} {name}\n" for pid, name in panes.items())
    monkeypatch.setattr(spawn, "_tmux", lambda *args: subprocess.CompletedProcess(args, 0, listing, ""))
    monkeypatch.setattr(spawn.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(
        argv, 0, f"{parents.get(int(argv[-1]), 1)}\n", ""))


@pytest.mark.parametrize(("pid", "other"), [(20, True), (21, True), (10, False), (99, False), (None, False)],
                         ids=["another-pane", "child-in-another-pane", "own-pane", "outside-tmux", "no-pid"])
def test_other_pane(monkeypatch, pid, other):
    _panes(monkeypatch, {10: "codex-docs", 20: "codex-docs-2"}, {21: 20})
    assert spawn.other_pane(LiveSession("claude", "s", pid=pid), "codex-docs") is other


def test_a_session_another_spawn_recorded_is_not_taken_twice(started, monkeypatch, tmp_path):
    spawn.record(spawn.Spawned("cursor-first", "cursor", str(tmp_path), "cursor:k9"))
    _sessions(monkeypatch, "cursor", lambda: [LiveSession("cursor", "k9", str(tmp_path))] if started else [])
    with pytest.raises(spawn.NotRegistered):
        spawn.start_agent("cursor", spawn.Launch(["agent"], {}), str(tmp_path), "cursor-second", 0)


def test_a_session_in_another_spawns_pane_is_not_taken(started, monkeypatch, tmp_path):
    monkeypatch.setattr(spawn, "other_pane", lambda session, name: True)
    _sessions(monkeypatch, "cursor", lambda: [LiveSession("cursor", "k9", str(tmp_path), pid=5)] if started else [])
    with pytest.raises(spawn.NotRegistered):
        spawn.start_agent("cursor", spawn.Launch(["agent"], {}), str(tmp_path), "cursor-second", 0)


def test_an_agent_stopped_while_it_registers_is_not_recorded_again(started, monkeypatch, tmp_path):
    def sessions():
        if started:
            spawn.stop(spawn.load_registry()["cursor-gone"])
        return [LiveSession("cursor", "k9", str(tmp_path))] if started else []
    monkeypatch.setattr(spawn, "_tmux", lambda *args: subprocess.CompletedProcess(args, 0, "", ""))
    _sessions(monkeypatch, "cursor", sessions)
    with pytest.raises(spawn.NotRegistered):
        spawn.start_agent("cursor", spawn.Launch(["agent"], {}), str(tmp_path), "cursor-gone", 0, exact_name=True)


def test_start_runs_the_harness_this_process_finds_not_the_one_tmux_would(monkeypatch, tmp_path):
    program = tmp_path / "codex"
    program.symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(tmp_path))
    sent = []
    monkeypatch.setattr(spawn, "_tmux", lambda *args: sent.append(args) or subprocess.CompletedProcess(args, 0, "", ""))
    spawn.start("codex-docs", "/w", spawn.Launch(["codex", "brief"], {}))
    assert sent[0][sent[0].index("--") + 1:] == (*spawn.HOLDER, str(program), "brief")


def test_start_prepares_claude_whatever_folder_its_command_is_in(monkeypatch, tmp_path):
    prepared = []
    monkeypatch.setattr(spawn, "prepare_claude", prepared.append)
    monkeypatch.setattr(spawn, "_tmux", lambda *args: subprocess.CompletedProcess(args, 0, "", ""))
    spawn.start("claude-docs", "/w", spawn.Launch([str(tmp_path / "claude"), "--", "brief"], {}))
    assert prepared == ["/w"]


def test_an_agent_whose_address_live_stop_filled_in_while_it_registered_still_starts(started, monkeypatch, tmp_path):
    def sessions():
        if started:
            # What `live stop` and the swarm watcher do while this agent registers.
            spawn.claim_addresses(spawn.load_registry(), lambda harness: [LiveSession("cursor", "k9", str(tmp_path))])
        return [LiveSession("cursor", "k9", str(tmp_path))] if started else []
    _sessions(monkeypatch, "cursor", sessions)
    assert spawn.start_agent("cursor", spawn.Launch(["agent"], {}), str(tmp_path), "cursor-docs", 0)[1].id == "k9"


def test_an_agent_given_another_session_meanwhile_does_not_take_a_second_one(started, monkeypatch, tmp_path):
    def sessions():
        if started:
            with spawn.changing() as registry:
                registry["cursor-docs"].address = "cursor:other"
        return [LiveSession("cursor", "k9", str(tmp_path))] if started else []
    _sessions(monkeypatch, "cursor", sessions)
    with pytest.raises(spawn.NotRegistered):
        spawn.start_agent("cursor", spawn.Launch(["agent"], {}), str(tmp_path), "cursor-docs", 0)


def test_stop_keeps_the_agent_that_took_the_name_since(killed):
    old = spawn.Spawned("codex-review", "codex", "/w/review", "codex:old", "", 1.0)
    spawn.record(spawn.Spawned("codex-review", "codex", "/w/review", "codex:new", "", 2.0))
    spawn.stop(old)
    assert spawn.load_registry()["codex-review"].address == "codex:new"


def test_stop_of_an_agent_stopped_already_leaves_the_session_that_took_its_name(killed):
    spawn.record(spawn.Spawned("codex-review", "codex", "/w/review", "codex:new", "", 2.0))
    spawn.stop(spawn.Spawned("codex-review", "codex", "/w/review", "codex:old", "", 1.0))
    assert killed == []


@pytest.fixture
def settings(tmp_path):
    """Claude Code's settings file, absent as on a machine where it never ran in any mode."""
    return tmp_path / "claude-config" / "settings.json"


@pytest.fixture
def accepted(settings):
    """The user accepted Claude Code's warning about running without permission prompts on this machine."""
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"skipDangerousModePermissionPrompt": True}))
    return settings


YOLO = ["--dangerously-skip-permissions", "--model", "opus"]


def test_a_claude_never_allowed_to_skip_permissions_would_wait_for_a_person(settings):
    assert spawn.unaccepted_mode("claude", YOLO, path=settings).startswith(
        "Claude Code was never allowed to run with --dangerously-skip-permissions on this machine")


def test_the_refusal_names_the_setting_that_records_the_acceptance(settings):
    assert f'{settings} has no "skipDangerousModePermissionPrompt": true' in spawn.unaccepted_mode("claude", YOLO, path=settings)


def test_the_refusal_says_only_the_user_may_accept(settings):
    assert "which only the user may accept" in spawn.unaccepted_mode("claude", YOLO, path=settings)


def test_the_refusal_names_the_mode_that_needs_no_acceptance(settings):
    assert spawn.unaccepted_mode("claude", YOLO, path=settings).endswith("--mode auto needs no acceptance.")


def test_the_refusal_names_the_machine_it_is_about(settings):
    assert "in a terminal on box-1 with `claude --dangerously-skip-permissions`" in spawn.unaccepted_mode(
        "claude", YOLO, "box-1", settings)


def test_a_claude_the_user_allowed_to_skip_permissions_waits_for_nobody(accepted):
    assert spawn.unaccepted_mode("claude", YOLO, path=accepted) == ""


@pytest.mark.parametrize("value", [False, "true", 1, None], ids=["false", "text", "number", "null"])
def test_only_a_true_setting_is_an_acceptance(settings, value):
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"skipDangerousModePermissionPrompt": value}))
    assert spawn.unaccepted_mode("claude", YOLO, path=settings) != ""


@pytest.mark.parametrize("content", ["{ half written", "[]", ""], ids=["cut", "a-list", "empty"])
def test_a_settings_file_that_cannot_be_read_is_no_acceptance(settings, content):
    settings.parent.mkdir(parents=True)
    settings.write_text(content)
    assert spawn.unaccepted_mode("claude", YOLO, path=settings) != ""


@pytest.mark.parametrize("flags", [[], ["--permission-mode", "auto"]], ids=["ask", "auto"])
def test_a_claude_in_a_mode_without_a_first_time_warning_waits_for_nobody(settings, flags):
    assert spawn.unaccepted_mode("claude", flags, path=settings) == ""


def test_another_tool_with_the_same_flag_has_no_such_warning(settings):
    assert spawn.unaccepted_mode("agy", ["--dangerously-skip-permissions"], path=settings) == ""


def test_the_check_never_writes_the_settings_file(settings):
    spawn.unaccepted_mode("claude", YOLO, path=settings)
    assert not settings.exists()


def test_the_flags_of_a_command_stop_at_its_brief():
    assert spawn.flags_of(["claude", "--model", "opus", "--", "run it with --dangerously-skip-permissions"]) == ["--model", "opus"]


def test_a_command_without_a_separator_is_all_flags():
    assert spawn.flags_of(["codex", "--model", "o", "brief"]) == ["--model", "o", "brief"]


def test_claude_in_yolo_mode_is_refused_before_tmux_runs_where_the_user_never_accepted(tmux_start, tmp_path):
    with pytest.raises(spawn.ModeNotAccepted):
        spawn.start("claude-docs", str(tmp_path), spawn.Launch(["claude", *YOLO, "--", "brief"], {}))
    assert tmux_start == []


def test_a_refused_start_leaves_claude_untrusting_the_folder(tmux_start, tmp_path):
    with pytest.raises(spawn.ModeNotAccepted):
        spawn.start("claude-docs", str(tmp_path), spawn.Launch(["claude", *YOLO, "--", "brief"], {}))
    assert not spawn.claude_config_path().exists()


def test_claude_in_yolo_mode_starts_where_the_user_accepted(tmux_start, accepted, tmp_path):
    spawn.start("claude-docs", str(tmp_path), spawn.Launch(["claude", *YOLO, "--", "brief"], {}))
    assert tmux_start[0][0] == "new-session"


def test_a_brief_that_quotes_the_flag_refuses_nothing(tmux_start, tmp_path):
    spawn.start("claude-docs", str(tmp_path), spawn.Launch(["claude", "--", "never pass --dangerously-skip-permissions"], {}))
    assert tmux_start[0][0] == "new-session"


def test_a_start_that_is_refused_leaves_the_settings_file_absent(tmux_start, settings, tmp_path):
    with pytest.raises(spawn.ModeNotAccepted):
        spawn.start("claude-docs", str(tmp_path), spawn.Launch(["claude", *YOLO, "--", "brief"], {}))
    assert not settings.exists()


@pytest.fixture
def tmux_start(monkeypatch):
    """The arguments `spawn.start` gives tmux, without running it."""
    calls = []
    monkeypatch.setattr(spawn, "_tmux", lambda *args: calls.append(args) or subprocess.CompletedProcess(args, 0, "", ""))
    return calls


def test_an_agent_started_from_a_separate_live_folder_gets_that_folder(tmux_start, tmp_path):
    spawn.start("cursor-docs", str(tmp_path), spawn.Launch(["agent"], {}))
    assert f"ONE_CONV_LIVE_DIR={os.environ['ONE_CONV_LIVE_DIR']}" in tmux_start[0]


def test_a_relative_live_folder_is_given_as_the_starters_own_path(tmux_start, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ONE_CONV_LIVE_DIR", "live")
    spawn.start("cursor-docs", "/", spawn.Launch(["agent"], {}))
    assert f"ONE_CONV_LIVE_DIR={os.path.abspath('live')}" in tmux_start[0]


def test_an_agent_started_from_the_usual_live_folder_is_started_without_the_variable(tmux_start, tmp_path, monkeypatch):
    monkeypatch.delenv("ONE_CONV_LIVE_DIR")
    spawn.start("cursor-docs", str(tmp_path), spawn.Launch(["sleep"], {}))
    assert tmux_start[0][tmux_start[0].index("--") + 1:][:3] == ("env", "-u", "ONE_CONV_LIVE_DIR")


def test_a_helper_is_started_in_the_starters_live_folder(tmux_start):
    spawn.start_detached("watch-ab12cd", ["sleep", "1"])
    assert f"ONE_CONV_LIVE_DIR={os.environ['ONE_CONV_LIVE_DIR']}" in tmux_start[0]


def test_a_helper_started_from_the_usual_live_folder_is_started_without_the_variable(tmux_start, monkeypatch):
    monkeypatch.delenv("ONE_CONV_LIVE_DIR")
    spawn.start_detached("watch-ab12cd", ["sleep", "1"])
    assert tmux_start[0][-5:] == ("env", "-u", "ONE_CONV_LIVE_DIR", "sleep", "1")


@pytest.fixture
def stale_server(monkeypatch):
    """A private tmux server that was started from live folder /srv/old; `seen()` is what a session started now finds."""
    if not shutil.which("tmux"):
        pytest.skip("needs tmux")
    sockets = tempfile.mkdtemp(dir="/tmp", prefix="oc-tmux-")
    monkeypatch.setenv("TMUX_TMPDIR", sockets)
    monkeypatch.delenv("TMUX", raising=False)
    subprocess.run(["tmux", "new-session", "-d", "-s", "keep", "sleep", "60"], check=True,
                   env={**os.environ, "ONE_CONV_LIVE_DIR": "/srv/old"})
    out = Path(sockets) / "seen"

    def seen():
        spawn.start("probe", sockets, spawn.Launch(["sh", "-c", f'echo "${{ONE_CONV_LIVE_DIR-unset}}" > {out}; sleep 5'], {}))
        deadline = time.monotonic() + 10
        while not (out.exists() and out.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        return out.read_text().strip()
    yield seen
    subprocess.run(["tmux", "kill-server"], check=False, capture_output=True)
    shutil.rmtree(sockets, ignore_errors=True)


def test_a_session_gets_the_starters_live_folder_not_the_one_its_tmux_server_was_started_from(stale_server, tmp_path, monkeypatch):
    monkeypatch.setenv("ONE_CONV_LIVE_DIR", str(tmp_path / "mine"))
    assert stale_server() == str(tmp_path / "mine")


def test_a_session_of_a_starter_without_a_live_folder_has_none_whatever_its_tmux_server_holds(stale_server, monkeypatch):
    monkeypatch.delenv("ONE_CONV_LIVE_DIR")
    assert stale_server() == "unset"


def test_a_session_started_in_another_folder_gets_the_starters_relative_live_folder_resolved(stale_server, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ONE_CONV_LIVE_DIR", "live")
    assert stale_server() == os.path.abspath("live")


def test_what_a_harness_sets_itself_wins_over_the_live_folder_of_its_starter(tmux_start, tmp_path):
    spawn.start("cursor-docs", str(tmp_path), spawn.Launch(["agent"], {"ONE_CONV_LIVE_DIR": "/srv/other"}))
    assert [arg for arg in tmux_start[0] if arg.startswith("ONE_CONV_LIVE_DIR=")] == ["ONE_CONV_LIVE_DIR=/srv/other"]


def test_tmux_starts_an_agent_while_the_registry_is_locked(monkeypatch, tmp_path):
    held = []

    def tmux(*args):
        if args[0] == "new-session":
            with spawn.registry_path().with_name("spawned.lock").open("a") as other:
                try:
                    spawn.fcntl.flock(other, spawn.fcntl.LOCK_EX | spawn.fcntl.LOCK_NB)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(spawn, "_tmux", tmux)
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: True)
    _sessions(monkeypatch, "cursor", lambda: [LiveSession("cursor", "k9", str(tmp_path))])
    with pytest.raises(spawn.NotRegistered):
        spawn.start_agent("cursor", spawn.Launch(["agent"], {}), str(tmp_path), "cursor-docs", 0, exact_name=True)
    assert held == [True]


CLAUDE_NO_LOGIN = """❯ say hi
  ⎿  Not logged in · Please run /login

────────────────────────────────────────
❯ Once fixed, send a message
────────────────────────────────────────
  ⏵⏵ auto mode on (shift+tab to cycle) · ← for agents              Not logged in · run /login
                                                                        ◐ medium · /effort"""
CODEX_NO_LOGIN = """  Welcome to Codex, OpenAI's command-line coding agent

  Choose how you want to use Codex.

> 1. Sign in with ChatGPT
     Usage included with Plus, Pro, Business, and Enterprise plans

  2. Sign in with Device Code
     Sign in from another device with a one-time code

  Press enter to continue"""
CLAUDE_WORKING_ON_LOGIN_WORDS = """❯ Fix the page that says Not logged in · run /login
  and the menu 1. Sign in with ChatGPT

✢ Forming… (3s)
────────────────────────────────────────
❯
────────────────────────────────────────
  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt"""


@pytest.mark.parametrize(("harness", "text", "login"), [
    ("claude", CLAUDE_NO_LOGIN, "claude auth login"),
    ("codex", CODEX_NO_LOGIN, "codex login --device-auth"),
    ("claude", CLAUDE_WORKING_ON_LOGIN_WORDS, ""),
    ("claude", "❯ explain the notice Not logged in · run /login to me\n" + "\n".join(f"line {n}" for n in range(14)), ""),
    ("codex", "› Fix 1. Sign in with ChatGPT\n\n  gpt-6 · 100% left", ""),
    ("cursor", CLAUDE_NO_LOGIN, ""),
], ids=["claude-status-line", "codex-sign-in-menu", "brief-with-the-words-while-working", "brief-above-the-interface",
        "codex-brief-with-the-words", "harness-without-a-notice"])
def test_no_login(harness, text, login):
    assert spawn.no_login(harness, text) == login


# Claude Code 2.1.357 started with a token the service does not accept, after its first turn.
CLAUDE_REFUSED = """ ▐▛███▛█   Claude Code v2.1.357
▝▜██████▀  Sonnet 5.6 · Claude subscription
⚠ Remote managed settings failed to load (authentication rejected (401)) · no remote policy applied · /status for details
❯ say hi in one word
∷ Please run /login · API Error: 401 OAuth access token is invalid.
────────────────────────────────────────
❯ Once fixed, send a message
────────────────────────────────────────
  ⏸ manual mode on · ? for shortcuts"""


@pytest.mark.parametrize(("harness", "text", "words"), [
    ("claude", CLAUDE_REFUSED, "API Error: 401"),
    ("claude", "  ⎿  API Error: 403 OAuth token has been revoked.\n❯ ", "API Error: 403"),
    ("claude", CLAUDE_REFUSED + "\n✢ Forming… (3s) · esc to interrupt", ""),
    ("claude", "❯ why did it say Please run /login · API Error: 401 yesterday?\n" + "\n".join(f"line {n}" for n in range(14)), ""),
    ("claude", CLAUDE_NO_LOGIN, ""),
    ("codex", CLAUDE_REFUSED, ""),
], ids=["token-not-accepted", "error-line-without-the-login-hint", "a-turn-runs", "brief-above-the-interface",
        "no-login-at-all", "harness-without-a-notice"])
def test_refused_login(harness, text, words):
    assert spawn.refused_login(harness, text) == words


def test_a_refused_login_names_the_variables_the_token_comes_from():
    assert "CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY" in spawn.turn_trouble("claude", CLAUDE_REFUSED)


def test_a_refused_login_gives_the_error_status():
    assert "login was refused on this machine (API Error: 401):" in spawn.turn_trouble("claude", CLAUDE_REFUSED)


def test_a_refused_login_carries_none_of_the_services_text():
    screen = "∷ Please run /login · API Error: 401 Authorization: Bearer canary-9f2c\n❯ Once fixed, send a message"
    assert "canary" not in spawn.turn_trouble("claude", screen)


def test_a_missing_login_names_the_command_that_logs_in():
    assert spawn.turn_trouble("codex", CODEX_NO_LOGIN) == "codex has no login on this machine: log it in with `codex login --device-auth`"


# Codex 0.177.4 and Claude Code 2.1.358 after a first turn on a model the account does not have.
CODEX_REFUSED_MODEL = """⚠ Your ChatGPT model list doesn't include `astra-6.3`. Check the spelling or use /model to choose another model.
› say hi
■ The 'astra-6.3' model is not supported when using Codex with a ChatGPT account.
────────────────────────────────────────
› Ask Codex to do anything
────────────────────────────────────────
  astra-6.3 high · ~/docs · Say hi
  ← for agents · ? for shortcuts"""
CLAUDE_REFUSED_MODEL = """❯ say hi
∷ There's an issue with the selected model (claude-nope-9). It may not exist or you may not have access to it. Run /model to pick a different model.
────────────────────────────────────────
❯ Once fixed, send a message
────────────────────────────────────────
  ⏵⏵ auto mode on (shift+tab to cycle)"""


@pytest.mark.parametrize(("harness", "text", "refused"), [
    ("codex", CODEX_REFUSED_MODEL, True),
    ("claude", CLAUDE_REFUSED_MODEL, True),
    ("codex", CODEX_REFUSED_MODEL + "\n• Working (3s • esc to interrupt)", False),
    ("codex", "› why 'The 'astra-6.3' model is not supported'?\n" + "\n".join(f"line {n}" for n in range(14)), False),
    ("claude", CLAUDE_REFUSED, False),
    ("cursor", CODEX_REFUSED_MODEL, False),
], ids=["codex", "claude", "a-turn-runs", "brief-above-the-interface", "a-refused-login", "harness-without-a-notice"])
def test_refused_model(harness, text, refused):
    assert spawn.refused_model(harness, text) is refused


def test_a_refused_model_says_where_the_names_are():
    assert "`/model` in codex lists the names" in spawn.turn_trouble("codex", CODEX_REFUSED_MODEL)


def test_an_agent_whose_model_is_refused_is_stopped_for_that_reason(started, monkeypatch, tmp_path):
    monkeypatch.setattr(spawn, "screen", lambda name, lines=15: CODEX_REFUSED_MODEL)
    monkeypatch.setattr(spawn, "_tmux", lambda *args: subprocess.CompletedProcess(args, 0, "", ""))
    _sessions(monkeypatch, "codex", lambda: [LiveSession("codex", "k9", str(tmp_path))] if started else [])
    with pytest.raises(spawn.NoTurn, match="was refused its model"):
        spawn.start_agent("codex", spawn.Launch(["codex"], {}), str(tmp_path), "codex-docs", 0)


def test_a_working_screen_has_no_login_trouble():
    assert spawn.turn_trouble("claude", CLAUDE_WORKING_ON_LOGIN_WORDS) == ""


class Screens:
    """An agent's screens in order, the last one repeating, read on a clock that only `sleep` moves."""

    def __init__(self, monkeypatch, *texts):
        self.texts, self.now, self.sleeps = list(texts), 0.0, 0
        monkeypatch.setattr(spawn, "screen", lambda name, lines=15: self.texts.pop(0) if len(self.texts) > 1 else self.texts[0])

    def sleep(self, seconds):
        self.now, self.sleeps = self.now + seconds, self.sleeps + 1

    def trouble(self, harness="claude"):
        return spawn.first_turn_trouble("claude-docs", harness, sleep=self.sleep, clock=lambda: self.now)


RUNNING = "❯ say hi\n✢ Forming… (1s)\n❯ \n  ⏵⏵ auto mode on · esc to interrupt"


def test_a_login_refused_after_the_turn_started_is_still_seen(monkeypatch):
    assert "login was refused" in Screens(monkeypatch, RUNNING, RUNNING, CLAUDE_REFUSED).trouble()


def test_a_turn_that_keeps_running_has_a_login_that_works(monkeypatch):
    assert Screens(monkeypatch, RUNNING).trouble() == ""


def test_a_turn_that_keeps_running_is_watched_only_until_its_login_shows(monkeypatch):
    screens = Screens(monkeypatch, RUNNING)
    screens.trouble()
    assert screens.sleeps * 0.5 == spawn.ACCEPTED_SECONDS


def test_an_interface_not_drawn_yet_is_watched_for_the_whole_wait(monkeypatch):
    screens = Screens(monkeypatch, "")
    screens.trouble()
    assert screens.now == spawn.FIRST_TURN_SECONDS


def test_a_notice_drawn_late_on_a_machine_that_just_booted_is_still_seen(monkeypatch):
    assert "has no login" in Screens(monkeypatch, *[""] * 20, CLAUDE_NO_LOGIN).trouble()


def test_a_notice_after_a_turn_that_ran_a_moment_is_still_seen(monkeypatch):
    assert "has no login" in Screens(monkeypatch, RUNNING, CLAUDE_NO_LOGIN).trouble()


def test_an_interface_still_being_drawn_is_not_taken_for_a_login_that_works(monkeypatch):
    drawing = [f"Claude Code\nloading {step}" for step in range(12)]
    assert "has no login" in Screens(monkeypatch, *drawing, CLAUDE_NO_LOGIN).trouble()


def test_an_interface_that_stays_as_it_is_has_a_login_that_works(monkeypatch):
    assert Screens(monkeypatch, "❯ say hi\n● Hi!\n❯").trouble() == ""


def test_an_interface_that_stays_as_it_is_is_watched_only_until_it_settled(monkeypatch):
    screens = Screens(monkeypatch, "❯ say hi\n● Hi!\n❯")
    screens.trouble()
    assert screens.now == spawn.SETTLED_SECONDS


def test_a_harness_without_a_login_notice_is_not_watched(monkeypatch):
    screens = Screens(monkeypatch, RUNNING)
    screens.trouble("cursor")
    assert screens.sleeps == 0


def test_an_agent_whose_login_is_refused_is_stopped_and_says_what_to_renew(started, monkeypatch, tmp_path):
    monkeypatch.setattr(spawn, "screen", lambda name, lines=15: CLAUDE_REFUSED)
    monkeypatch.setattr(spawn, "_tmux", lambda *args: subprocess.CompletedProcess(args, 0, "", ""))
    _sessions(monkeypatch, "claude", lambda: [LiveSession("claude", "k9", str(tmp_path))] if started else [])
    with pytest.raises(spawn.NoLogin, match=r"claude's login was refused on this machine \(API Error: 401\): its token is "
                                             r"invalid, expired or revoked"):
        spawn.start_agent("claude", spawn.Launch(["claude"], {}), str(tmp_path), "claude-docs", 0)


def test_an_agent_whose_login_is_refused_does_not_stay_recorded(started, monkeypatch, tmp_path):
    monkeypatch.setattr(spawn, "screen", lambda name, lines=15: CLAUDE_REFUSED)
    monkeypatch.setattr(spawn, "_tmux", lambda *args: subprocess.CompletedProcess(args, 0, "", ""))
    _sessions(monkeypatch, "claude", lambda: [LiveSession("claude", "k9", str(tmp_path))] if started else [])
    with pytest.raises(spawn.NoLogin):
        spawn.start_agent("claude", spawn.Launch(["claude"], {}), str(tmp_path), "claude-docs", 0)
    assert spawn.load_registry() == {}


def test_an_agent_without_a_login_is_stopped_and_named(started, monkeypatch, tmp_path):
    monkeypatch.setattr(spawn, "screen", lambda name, lines=15: CLAUDE_NO_LOGIN)
    monkeypatch.setattr(spawn, "_tmux", lambda *args: subprocess.CompletedProcess(args, 0, "", ""))
    _sessions(monkeypatch, "claude", lambda: [LiveSession("claude", "k9", str(tmp_path))] if started else [])
    with pytest.raises(spawn.NoLogin, match="claude auth login"):
        spawn.start_agent("claude", spawn.Launch(["claude"], {}), str(tmp_path), "claude-docs", 0)


def test_an_agent_without_a_login_does_not_stay_recorded(started, monkeypatch, tmp_path):
    monkeypatch.setattr(spawn, "screen", lambda name, lines=15: CLAUDE_NO_LOGIN)
    monkeypatch.setattr(spawn, "_tmux", lambda *args: subprocess.CompletedProcess(args, 0, "", ""))
    _sessions(monkeypatch, "claude", lambda: [LiveSession("claude", "k9", str(tmp_path))] if started else [])
    with pytest.raises(spawn.NoLogin):
        spawn.start_agent("claude", spawn.Launch(["claude"], {}), str(tmp_path), "claude-docs", 0)
    assert spawn.load_registry() == {}


def test_spawn_names_the_missing_login_of_an_agent_that_never_registers(started, monkeypatch, tmp_path):
    _sessions(monkeypatch, "codex", lambda: [])
    monkeypatch.setattr(spawn, "screen", lambda name, lines=15: CODEX_NO_LOGIN)
    result = CliRunner().invoke(build_live_group(["one-conv"]),
                                ["spawn", "codex", "--cwd", str(tmp_path), "--brief", "b", "--timeout", "0", "--yes"])
    assert "it has no login (codex login --device-auth)" in result.output


@pytest.fixture
def agy_rules(tmp_path, monkeypatch):
    """What agy is told for a session in /w, when the user's own settings deny a tool and trust a folder."""
    (tmp_path / "settings.json").write_text(json.dumps({"permissions": {"deny": ["mcp(x/y)"]}, "trustedWorkspaces": ["/mine"]}))
    monkeypatch.setenv("ONE_CONV_AGY_HOME", str(tmp_path))
    argv = spawn.launch("agy", "brief", "/w", []).argv
    return json.loads(argv[argv.index("--settings") + 1])


def test_agy_trusts_the_folder_it_is_started_in(agy_rules):
    assert "/w" in agy_rules["trustedWorkspaces"]


def test_agy_may_call_the_one_conv_tools(agy_rules):
    assert "mcp(one-conv/send_message)" in agy_rules["permissions"]["allow"]


def test_agy_keeps_the_users_own_denials(agy_rules):
    assert agy_rules["permissions"]["deny"] == ["mcp(x/y)"]
