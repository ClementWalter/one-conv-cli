"""`one-conv live swarm`: members, briefs, the roster and stopping a swarm."""

import json

import pytest
from click.testing import CliRunner

from one_conv.live import charter, router, spawn, swarm, swarm_watch
from one_conv.live.cli import build_live_group
from one_conv.live.model import LiveSession

SENDER = LiveSession("claude", "c1")
MEMBERS = [swarm.Member("claude", "opus"), swarm.Member("codex")]


def test_member_without_model():
    assert swarm.parse_member("omp") == swarm.Member("omp")


def test_member_with_model():
    assert swarm.parse_member("codex:gpt-6.3-astra") == swarm.Member("codex", "gpt-6.3-astra")


def test_member_with_unknown_harness_is_refused():
    with pytest.raises(ValueError, match="unknown harness"):
        swarm.parse_member("gemini:pro")


def test_member_model_goes_to_the_harness():
    assert swarm.Member("claude", "fable").harness_args() == ["--model", "fable"]


def test_member_without_model_adds_no_argument():
    assert swarm.Member("claude").harness_args() == []


def test_installed_keeps_harnesses_on_path():
    assert swarm.installed(lambda cli: cli in ("claude", "agent")) == [swarm.Member("claude"), swarm.Member("cursor")]


def test_fill_puts_the_goal_in_its_slot():
    assert swarm.fill("do {goal} now", "X") == "do X now"


def test_fill_appends_the_goal_without_a_slot():
    assert swarm.fill("team rules", "X") == "team rules\n\nX"


def test_default_prompt_names_the_initiator_as_judge():
    assert "The initiator weighs the result" in swarm.DEFAULT_PROMPT


def test_default_prompt_ends_with_the_goal():
    assert swarm.fill(swarm.DEFAULT_PROMPT, "ship it").endswith("here's the goal of the task: ship it")


def test_brief_names_the_report_target():
    assert "`send_message` tool to `claude:c1`" in swarm.brief("p", "g", "ab12", 2, MEMBERS, "claude:c1", "/w")


def test_brief_asks_for_a_regular_report():
    assert "as a regular message (not fyi)" in swarm.brief("p", "g", "ab12", 1, MEMBERS, None, "/w")


def test_brief_keeps_votes_out_of_fyi():
    assert "an fyi wakes nobody" in swarm.brief("p", "g", "ab12", 2, MEMBERS, None, "/w")


def test_brief_without_initiator_reports_to_user_inbox():
    assert "tool to `user`" in swarm.brief("p", "g", "ab12", 1, MEMBERS, None, "/w")


def test_brief_tells_the_lead_it_leads():
    assert "You are the lead" in swarm.brief("p", "g", "ab12", 1, MEMBERS, None, "/w")


def test_brief_tells_a_member_who_leads():
    assert "The lead is member 1" in swarm.brief("p", "g", "ab12", 2, MEMBERS, None, "/w")


def test_brief_marks_the_member_itself():
    assert "  2. codex  (you)" in swarm.brief("p", "g", "ab12", 2, MEMBERS, None, "/w")


def test_brief_names_the_board_topic():
    assert "`swarm-ab12`" in swarm.brief("p", "g", "ab12", 1, MEMBERS, None, "/w")


def test_brief_queues_builds_machine_wide():
    assert "`one-conv live run -- COMMAND`" in swarm.brief("p", "g", "ab12", 2, MEMBERS, None, "/w")


def test_brief_leaves_the_queue_a_choice():
    assert "Run a light or urgent command directly" in swarm.brief("p", "g", "ab12", 2, MEMBERS, None, "/w")


def test_brief_shares_code_as_tested_diffs():
    assert "`one-conv live check -- TEST`" in swarm.brief("p", "g", "ab12", 2, MEMBERS, None, "/w")


def test_tmux_name_has_no_dots():
    assert swarm.tmux_name("ab12", 3, swarm.Member("codex", "gpt-6.3-astra")) == "swarm-ab12-3-codex-gpt-6-3-astra"


def test_roster_lists_addresses():
    assert "  2. codex: codex:x2" in swarm.roster("ab12", [(1, MEMBERS[0], "claude:x1"), (2, MEMBERS[1], "codex:x2")], 1)


def test_members_of_selects_its_swarm():
    rows = [spawn.Spawned("swarm-ab12-1-claude", "claude", "/w"), spawn.Spawned("swarm-ff00-1-claude", "claude", "/w"),
            spawn.Spawned("hired", "claude", "/w", swarm="ab12")]
    assert swarm.members_of("ab12", {row.tmux: row for row in rows}) == [rows[0], rows[2]]


@pytest.fixture
def run_swarm(monkeypatch, tmp_path):
    """Runs `live swarm` with two cursor members that register on start; returns (result, starts, sends)."""
    starts, sends = [], []
    monkeypatch.setattr(spawn, "start", lambda name, cwd, command: starts.append((name, command)))
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: bool(starts))
    monkeypatch.setattr(router, "whoami", lambda *a, **kw: SENDER)
    monkeypatch.setattr(router.ADAPTERS["cursor"], "list_sessions",
                        lambda: [LiveSession("cursor", f"k{n}", str(tmp_path)) for n in range(len(starts))])
    monkeypatch.setattr(router, "send", lambda target, text, *a, **kw: sends.append((target, text)))
    monkeypatch.setattr(swarm, "new_id", lambda: "ab12")
    monkeypatch.setattr(spawn, "start_detached", lambda name, argv, note="": starts.append((name, argv)))

    def run(*extra):
        args = ["swarm", "build it", "--cwd", str(tmp_path), "--agent", "cursor:gpt-5", "--agent", "cursor", *extra]
        return CliRunner().invoke(build_live_group(["one-conv"]), args), starts, sends
    return run


def test_dry_run_starts_nothing(run_swarm):
    _, starts, _ = run_swarm()
    assert starts == []


def test_dry_run_shows_the_lead_brief(run_swarm):
    result, _, _ = run_swarm()
    assert "here's the goal of the task: build it" in result.output


def test_swarm_starts_every_member(run_swarm):
    _, starts, _ = run_swarm("--yes")
    assert [name for name, _ in starts[:2]] == ["swarm-ab12-1-cursor-gpt-5", "swarm-ab12-2-cursor"]


def test_swarm_starts_its_watcher(run_swarm):
    _, starts, _ = run_swarm("--yes")
    assert starts[2] == ("watch-ab12", [str(swarm_watch.LAUNCHER), "live", "swarm-watch", "ab12", "--mode", "yolo"])


def test_swarm_records_its_lead(run_swarm):
    run_swarm("--lead", "2", "--yes")
    assert [row.lead for row in spawn.load_registry().values()] == [False, True]


def test_swarm_members_run_without_prompts_by_default(run_swarm):
    _, starts, _ = run_swarm("--yes")
    assert "--yolo" in starts[0][1].argv


def test_swarm_mode_can_ask(run_swarm):
    _, starts, _ = run_swarm("--mode", "ask", "--yes")
    assert "--yolo" not in starts[0][1].argv


def test_swarm_passes_each_model(run_swarm):
    _, starts, _ = run_swarm("--yes")
    assert starts[0][1].argv[-4:-2] == ["--model", "gpt-5"]


def test_swarm_sends_the_roster_to_every_member(run_swarm):
    _, _, sends = run_swarm("--yes")
    assert [target for target, _ in sends] == ["cursor:k0", "cursor:k1"]


def test_roster_names_every_address(run_swarm):
    _, _, sends = run_swarm("--yes")
    assert "  1. cursor gpt-5: cursor:k0  (lead)\n  2. cursor: cursor:k1" in sends[1][1]


def test_swarm_json_reports_members(run_swarm):
    result, _, _ = run_swarm("--yes", "--json")
    assert [m["address"] for m in json.loads(result.output)["members"]] == ["cursor:k0", "cursor:k1"]


def test_lead_out_of_range_is_refused(run_swarm):
    result, _, _ = run_swarm("--lead", "3")
    assert result.exit_code == 2


def test_prompt_file_replaces_the_prompt(run_swarm, tmp_path):
    (tmp_path / "p.md").write_text("custom rules for {goal}")
    _, starts, _ = run_swarm("--prompt-file", str(tmp_path / "p.md"), "--yes")
    assert starts[0][1].argv[-1].endswith("custom rules for build it")


def test_stop_swarm_stops_only_its_members(run_swarm, monkeypatch):
    run_swarm("--yes")
    spawn.record(spawn.Spawned("claude-other", "claude", "/w", "claude:z"))
    stopped = []
    monkeypatch.setattr(spawn, "stop", lambda row: stopped.append(row.tmux) or True)
    CliRunner().invoke(build_live_group(["one-conv"]), ["stop", "--swarm", "ab12", "--yes"])
    assert stopped == ["swarm-ab12-1-cursor-gpt-5", "swarm-ab12-2-cursor"]


def test_default_prompt_makes_staffing_the_leads_job():
    assert "It sets the direction, splits, staffs" in swarm.DEFAULT_PROMPT


def test_default_prompt_forbids_an_invented_cap():
    assert "a cap on people, agents or sub-swarms counts only where the goal says that the user set it" in swarm.DEFAULT_PROMPT


def test_default_prompt_leaves_decisions_to_their_owner():
    assert "Everything else is decided by one name, never by a vote" in swarm.DEFAULT_PROMPT


@pytest.mark.parametrize("department", charter.DEPARTMENTS)
def test_default_prompt_names_each_department(department):
    assert f"`{department}`" in swarm.DEFAULT_PROMPT


def test_default_prompt_weighs_speed():
    assert "A right result delivered late is judged as a slow team" in swarm.DEFAULT_PROMPT


def test_brief_tells_how_to_fire():
    assert "`one-conv live stop ADDRESS --yes`" in swarm.brief("p", "g", "ab12", 2, MEMBERS, None, "/w")


def test_lead_brief_asks_to_size_the_team():
    assert "size the company to the work" in swarm.brief("p", "g", "ab12", 1, MEMBERS, None, "/w", lead=1)


def test_member_brief_leaves_sizing_to_the_lead():
    assert "size the company to the work" not in swarm.brief("p", "g", "ab12", 2, MEMBERS, None, "/w", lead=1)


def test_default_prompt_keeps_the_lead_orchestrating():
    assert "The lead runs the company and does not do its work" in swarm.DEFAULT_PROMPT


def test_default_prompt_replaces_a_silent_member():
    assert "A member who goes silent is chased once, then replaced" in swarm.DEFAULT_PROMPT


def test_default_prompt_keeps_staffing_from_the_initiator():
    assert "never tell it that a member died, got stuck" in swarm.DEFAULT_PROMPT


def test_brief_hires_in_the_mode_of_the_swarm():
    assert "--mode auto --brief" in swarm.brief("p", "g", "ab12", 1, MEMBERS, None, "/w", mode="auto")


@pytest.mark.parametrize("rule", [
    "one-conv board state",
    "one-conv board claim TOPIC WORK --yes",
    "one-conv board vote TOPIC CLAIM 0.9",
    "Ten who agree after reading each other are one",
    "find the one experiment that tells the two sides apart",
])
def test_the_prompt_teaches_how_a_swarm_converges(rule):
    assert rule in swarm.DEFAULT_PROMPT.replace("\\\n", "")
