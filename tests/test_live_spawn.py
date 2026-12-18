"""`one-conv live spawn`: the harness command, the reply header, the tmux name and the wait for registration."""

import json
import subprocess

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


def test_spawn_dry_run_shows_the_mode_flag(started):
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "claude", "--mode", "yolo", "--brief", "b"])
    assert "--dangerously-skip-permissions" in result.output


def test_spawn_refuses_a_mode_the_harness_lacks(started):
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "omp", "--mode", "auto", "--brief", "b"])
    assert "omp has no auto mode" in result.output


def test_agy_launch_passes_its_language_server_token(monkeypatch):
    monkeypatch.setattr(agy, "launch_command", lambda args: (["agy", "--csrf_token=t", *args], {agy.TOKEN_ENV: "t"}))
    assert spawn.launch("agy", "brief", "/w", []).env == {agy.TOKEN_ENV: "t"}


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


def test_tmux_start_runs_the_command_without_a_shell(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    spawn.start("s", "/w", spawn.Launch(["codex", "a b; rm -rf ~"], {}))
    assert calls[0][-3:] == ["--", "codex", "a b; rm -rf ~"]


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
    spawn.claim_addresses(registry, lambda harness: sessions)
    assert registry["codex-docs"].address == ""


def test_claim_saves_the_claimed_address(monkeypatch):
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: True)
    spawn.claim_addresses({"codex-docs": _unregistered([])}, lambda harness: [LiveSession("codex", "new", "/w/docs")])
    assert spawn.load_registry()["codex-docs"].address == "codex:new"
