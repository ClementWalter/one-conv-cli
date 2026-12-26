"""A swarm across machines: members `HARNESS[:MODEL]@NODE`, their briefs and roster, and `live stop` on every machine."""

import json

import pytest
from click.testing import CliRunner

from one_conv.live import box, box_create, nodes, remote, router, spawn, spawn_remote, swarm, swarm_watch
from one_conv.live.cli import build_live_group
from one_conv.live.model import LiveSession

SENDER = LiveSession("claude", "c1")
COMMIT = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


@pytest.mark.parametrize(("spec", "member"), [
    ("codex", swarm.Member("codex")),
    ("claude:opus", swarm.Member("claude", "opus")),
    ("codex@box-1", swarm.Member("codex", "", "box-1")),
    ("claude:opus@box-1", swarm.Member("claude", "opus", "box-1")),
])
def test_parse_member(spec, member):
    assert swarm.parse_member(spec) == member


@pytest.mark.parametrize("spec", ["codex@", "codex@Box 1", "codex@box/1"])
def test_a_member_on_no_machine_name_is_refused(spec):
    with pytest.raises(ValueError, match="is no machine name"):
        swarm.parse_member(spec)


def test_a_member_elsewhere_is_labelled_with_its_machine():
    assert swarm.Member("claude", "opus", "box-1").label == "claude opus on box-1"


def test_a_member_elsewhere_keeps_the_session_name_of_its_kind():
    assert swarm.tmux_name("ab12cd", 2, swarm.Member("claude", "opus", "box-1")) == "swarm-ab12cd-2-claude-opus"


HERE = [swarm.Member("claude"), swarm.Member("codex")]
SPREAD = [swarm.Member("claude"), swarm.Member("codex", "", "box-1")]


def brief(members, index=1, boxes=False):
    return swarm.brief(swarm.DEFAULT_PROMPT, "ship it", "ab12cd", index, members, "mac/claude:c1", "/w", 1, "yolo", "mac", boxes)


def test_members_of_one_machine_are_told_they_share_a_folder():
    assert "You share one folder" in brief(HERE)


def test_members_across_machines_are_told_what_links_them():
    assert "Only the relay links two machines: messages, the board, and commits." in brief(SPREAD)


def test_members_across_machines_are_told_which_machine_the_others_run_on():
    assert "a member marked `on NODE` runs there, the others on `mac`" in brief(SPREAD)


def test_members_across_machines_are_told_how_code_moves():
    assert "`one-conv live code fetch NODE [REF|CHANGE_ID]`" in brief(SPREAD)


def test_members_across_machines_are_not_told_they_share_a_folder():
    assert "You share one folder" not in brief(SPREAD)


def test_members_across_machines_can_hire_onto_a_machine():
    assert "adding `--on NODE` to start it on another machine" in brief(SPREAD, 2)


def test_members_are_told_a_silent_machine_is_not_a_lost_member():
    assert "reported as unreachable, not as lost" in brief(SPREAD, 2)


def test_a_lead_that_can_rent_is_told_how_to_rent_use_and_delete_a_box():
    assert "one-conv live box rm NAME --delete-vm --yes" in brief(HERE, boxes=True)


def test_a_lead_that_can_rent_is_told_how_to_hire_into_its_swarm_there():
    assert "one-conv live spawn HARNESS --on NAME --swarm ab12cd --mode yolo" in brief(HERE, boxes=True)


def test_a_lead_is_told_several_boxes_can_be_rented_at_once():
    assert "one-conv live box create NAME [NAME...] --yes" in brief(HERE, boxes=True)


def test_a_lead_is_told_to_use_auto_mode_where_yolo_is_refused():
    assert "Where one-conv refuses yolo, use `--mode auto`" in brief(HERE, boxes=True)


def test_a_lead_is_told_never_to_accept_the_yolo_warning_for_the_user():
    assert "never accept that warning for the user" in brief(HERE, boxes=True)


def test_only_the_lead_is_told_how_to_rent():
    assert "rent a box" not in brief(HERE, 2, boxes=True)


def test_a_lead_that_cannot_rent_is_not_told_how_to():
    assert "rent a box" not in brief(HERE)


def test_a_brief_across_machines_reads_back_with_its_members():
    assert swarm.read_brief(brief(SPREAD, boxes=True)).labels == {1: "claude", 2: "codex on box-1"}


def test_a_roster_across_machines_reads_back_with_addresses_every_machine_writes_to():
    text = swarm.roster("ab12cd", [(1, SPREAD[0], "mac/claude:a"), (2, SPREAD[1], "box-1/codex:b")], 1)
    assert swarm.read_roster(text)[1] == {1: "mac/claude:a", 2: "box-1/codex:b"}


class World:
    """The other machines and this one's tmux: what was started where, and what was sent."""

    def __init__(self):
        self.asked, self.prepared, self.answers, self.ready, self.here, self.sent = [], [], {}, {}, [], []
        self.dirty, self.rentable, self.asked_rentable = 0, False, 0
        # The machines on the relay and whether each is on; `unaccepted` are those where the user
        # never accepted Claude Code's warning about running without permission prompts.
        # What the harnesses of a machine have left, as it reports it.
        self.subscriptions = {}
        self.on, self.unaccepted, self.checked = {"box-1": True, "box-2": True}, set(), []

    def call(self, node, kind, timeout=60, **fields):
        if kind == "agent-check":
            self.checked.append(node)
            return {"node": node, "refusal": f"never allowed on {node}" if node in self.unaccepted else ""}
        if kind == "subscriptions":
            return {"subscriptions": self.subscriptions.get(node, [])}
        self.asked.append((node, kind, fields))
        answer = self.answers.get((node, kind))
        if isinstance(answer, Exception):
            raise answer
        if answer is None and kind == "agent-start":
            return {"node": node, "address": f"{node}/{fields['harness']}:on-{node}", "state": "registered"}
        return answer or {}

    def prepare(self, machines, cwd, create, harnesses, say):
        self.prepared.append((list(machines), create, harnesses))
        self.on.update(dict.fromkeys(machines, True))
        return {node: self.ready.get(node, f"/srv/code/{node}") for node in machines}

    def start_here(self, harness, command, cwd, name, timeout, by="", swarm_id="", exact_name=False, started=None):
        row = spawn.Spawned(name, harness, cwd, f"{harness}:h{len(self.here)}", by, swarm=swarm_id)
        self.here.append((row, command))
        spawn.record(row)
        return row, LiveSession(harness, f"h{len(self.here) - 1}", cwd)

    def can_create(self):
        self.asked_rentable += 1
        return self.rentable

    def starts(self, node):
        return [fields for there, kind, fields in self.asked if kind == "agent-start" and there == node]


@pytest.fixture
def world(monkeypatch, tmp_path):
    """This machine as node `mac`, whose session `claude:c1` starts swarm ab12cd from a repository at COMMIT.

    Its user accepted Claude Code's warning about running without permission prompts here.
    """
    result = World()
    result.settings = tmp_path / "claude-config" / "settings.json"
    result.settings.parent.mkdir(parents=True, exist_ok=True)
    result.settings.write_text(json.dumps({"skipDangerousModePermissionPrompt": True}))
    monkeypatch.setattr(box_create, "relay", lambda: None)
    monkeypatch.setattr(nodes, "listed", lambda hub: [{"node": node, "online": on} for node, on in result.on.items()])
    monkeypatch.setattr(router, "node_name", lambda: "mac")
    monkeypatch.setattr(router, "whoami", lambda *a, **kw: SENDER)
    monkeypatch.setattr(router, "list_all", lambda harness=None: [])
    monkeypatch.setattr(router, "send", lambda target, text, *a, **kw: result.sent.append((target, text)))
    monkeypatch.setattr(remote, "call", result.call)
    monkeypatch.setattr(spawn, "start_agent", result.start_here)
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: False)
    monkeypatch.setattr(spawn_remote, "prepare", result.prepare)
    monkeypatch.setattr(spawn_remote, "commit_of", lambda cwd: (COMMIT, result.dirty))
    monkeypatch.setattr(spawn_remote, "plan", lambda node, create: f"{node}: {'rented first' if create else 'on the relay'}")
    monkeypatch.setattr(box_create, "can_create", result.can_create)
    monkeypatch.setattr(box_create, "logged_in", lambda: True)
    monkeypatch.setattr(swarm, "new_id", lambda: "ab12cd")
    monkeypatch.setattr(swarm_watch, "start", lambda swarm_id, mode, backups=(): None)
    return result


def run(tmp_path, *options, agents=("claude", "codex@box-1", "claude:opus@box-2"), yes=True):
    arguments = ["swarm", "ship it", "--cwd", str(tmp_path), *[part for agent in agents for part in ("--agent", agent)]]
    return CliRunner().invoke(build_live_group(["one-conv"]), [*arguments, *(["--yes"] if yes else []), *options])


def test_a_preview_names_the_machine_and_commit_of_a_member_elsewhere(world, tmp_path):
    assert f"     on box-1, in a checkout of commit {COMMIT[:12]}" in run(tmp_path, yes=False).output


def test_a_preview_says_what_happens_to_each_machine(world, tmp_path):
    assert "\n  box-1: rented first\n  box-2: rented first\n" in run(tmp_path, "--create", yes=False).output


def test_a_preview_keeps_its_tmux_names_aligned_under_a_long_label(world, tmp_path):
    output = run(tmp_path, agents=("codex@box-1", "claude:claude-opus-5-6@box-2"), yes=False).output
    assert len({line.index(" tmux swarm-") for line in output.splitlines() if " tmux swarm-" in line}) == 1


def test_a_preview_touches_no_machine(world, tmp_path):
    run(tmp_path, yes=False)
    assert (world.asked, world.checked, world.prepared, world.here) == ([], [], [], [])


def test_a_claude_in_yolo_mode_is_refused_where_the_user_never_accepted_that_mode(world, tmp_path):
    world.settings.unlink()
    assert "member 1 (claude): Claude Code was never allowed to run with --dangerously-skip-permissions on this machine" in run(
        tmp_path).output


def test_a_refused_swarm_says_no_member_was_started(world, tmp_path):
    world.settings.unlink()
    assert run(tmp_path).output.rstrip().endswith("--mode auto needs no acceptance. No member was started.")


def test_a_refused_swarm_exits_with_an_error(world, tmp_path):
    world.settings.unlink()
    assert run(tmp_path).exit_code == 1


def test_a_swarm_refused_for_this_machine_readies_and_starts_nothing(world, tmp_path):
    world.settings.unlink()
    run(tmp_path)
    assert (world.prepared, world.here, world.asked) == ([], [], [])


def test_a_preview_refuses_too_where_the_user_never_accepted_that_mode(world, tmp_path):
    world.settings.unlink()
    assert "No member was started." in run(tmp_path, yes=False).output


def test_a_claude_on_a_machine_that_never_accepted_yolo_mode_is_refused_in_that_machines_words(world, tmp_path):
    world.unaccepted = {"box-2"}
    assert "member 3 (claude opus on box-2): never allowed on box-2 No member was started." in run(tmp_path).output


def test_a_swarm_refused_for_another_machine_readies_and_starts_nothing(world, tmp_path):
    world.unaccepted = {"box-2"}
    run(tmp_path)
    assert (world.prepared, world.here, world.asked) == ([], [], [])


def test_a_machine_that_was_off_is_asked_once_it_is_on_and_before_any_member_starts(world, tmp_path):
    world.on["box-2"], world.unaccepted = False, {"box-2"}
    run(tmp_path)
    assert (len(world.prepared), world.here, world.asked) == (1, [], [])


def test_a_claude_in_yolo_mode_starts_on_a_rented_machine_once_accepted_here(world, tmp_path):
    del world.on["box-2"]
    run(tmp_path, "--create")
    assert len(world.starts("box-2")) == 1


@pytest.fixture
def renting_unaccepted(world):
    """box-2 would be rented, by a machine whose user never accepted Claude Code's yolo mode."""
    del world.on["box-2"]
    world.settings.unlink()
    return world


RENTED_CLAUDE = ("codex@box-1", "claude:opus@box-2")


@pytest.mark.parametrize("yes", [True, False], ids=["start", "preview"])
def test_a_machine_to_rent_is_refused_what_was_never_accepted_here(renting_unaccepted, tmp_path, yes):
    assert "member 2 (claude opus on box-2): box-2 would be a new machine, allowed what this one is." in run(
        tmp_path, "--create", agents=RENTED_CLAUDE, yes=yes).output


def test_no_machine_is_rented_for_a_member_that_would_wait_for_a_person(renting_unaccepted, tmp_path):
    run(tmp_path, "--create", agents=RENTED_CLAUDE)
    assert renting_unaccepted.prepared == []


def test_only_a_claude_in_yolo_mode_has_its_machine_asked(world, tmp_path):
    run(tmp_path)
    assert set(world.checked) == {"box-2"}


def test_auto_mode_asks_no_machine_about_a_warning(world, tmp_path):
    run(tmp_path, "--mode", "auto")
    assert world.checked == []


def test_auto_mode_starts_a_claude_where_the_user_never_accepted_yolo_mode(world, tmp_path):
    world.settings.unlink()
    world.unaccepted = {"box-2"}
    run(tmp_path, "--mode", "auto")
    assert (len(world.here), len(world.starts("box-2"))) == (1, 1)


def test_every_machine_is_made_ready_at_once_before_any_member_starts(world, tmp_path):
    run(tmp_path, "--create")
    assert world.prepared == [(["box-1", "box-2"], True, {"box-1": "codex", "box-2": "claude"})]


def test_a_member_elsewhere_starts_on_its_machine_under_its_swarm_session_name(world, tmp_path):
    run(tmp_path)
    assert world.starts("box-1")[0]["tmux"] == "swarm-ab12cd-2-codex"


def test_a_member_elsewhere_starts_in_the_checkout_of_its_machine(world, tmp_path):
    run(tmp_path)
    assert world.starts("box-2")[0]["cwd"] == "/srv/code/box-2"


def test_a_member_elsewhere_is_briefed_with_its_own_folder(world, tmp_path):
    run(tmp_path)
    assert world.starts("box-2")[0]["brief"].startswith("Swarm ab12cd: you are member 3 of 3, started together in /srv/code/box-2.")


def test_a_member_elsewhere_gets_its_model(world, tmp_path):
    run(tmp_path)
    assert world.starts("box-2")[0]["args"] == ["--model", "opus"]


def test_a_member_elsewhere_joins_the_swarm_on_its_machine(world, tmp_path):
    run(tmp_path)
    assert world.starts("box-1")[0]["swarm"] == "ab12cd"


def test_every_brief_names_the_initiator_as_every_machine_writes_to_it(world, tmp_path):
    run(tmp_path)
    assert "tool to `mac/claude:c1`, the task initiator" in world.starts("box-1")[0]["brief"]


def test_a_member_here_is_recorded_as_started_by_the_full_address_too(world, tmp_path):
    run(tmp_path)
    assert world.here[0][0].by == "mac/claude:c1"


def test_the_roster_reaches_every_member_at_an_address_every_machine_writes_to(world, tmp_path):
    run(tmp_path)
    assert [target for target, _ in world.sent] == ["mac/claude:h0", "box-1/codex:on-box-1", "box-2/claude:on-box-2"]


def test_the_roster_names_a_member_here_with_this_machines_name(world, tmp_path):
    run(tmp_path)
    assert "  1. claude: mac/claude:h0  (lead)" in world.sent[0][1]


def test_a_lead_elsewhere_is_recorded_as_lead_here(world, tmp_path):
    run(tmp_path, "--lead", "2")
    assert spawn.load_registry()["box-1:swarm-ab12cd-2-codex"].lead is True


def test_a_machine_that_is_not_ready_fails_its_members_only(world, tmp_path):
    world.ready["box-1"] = box.BoxError("box-1 is not ready:\ncodex: no login")
    run(tmp_path)
    assert (len(world.starts("box-1")), len(world.starts("box-2")), len(world.here)) == (0, 1, 1)


def test_a_failed_member_makes_the_command_fail(world, tmp_path):
    world.ready["box-1"] = box.BoxError("box-1 is not ready")
    assert run(tmp_path).exit_code == 1


def test_a_failed_member_says_why(world, tmp_path):
    world.answers[("box-1", "agent-start")] = remote.Refused("codex has no login on box-1: log it in with `codex login --device-auth`")
    assert "member 2 (codex on box-1) failed: codex has no login on box-1" in run(tmp_path).output


def test_json_names_the_machine_of_each_member(world, tmp_path):
    members = json.loads(run(tmp_path, "--json").output)["members"]
    assert [member["node"] for member in members] == ["mac", "box-1", "box-2"]


def test_json_keeps_every_failure_when_no_member_started(world, tmp_path):
    world.answers[("box-1", "agent-start")] = remote.Refused("codex has no login on box-1")
    result = json.loads(run(tmp_path, "--json", agents=["codex@box-1"]).output)
    assert result["failed"][0]["error"].startswith("codex has no login on box-1")


def test_json_keeps_the_swarm_id_when_no_member_started(world, tmp_path):
    world.answers[("box-1", "agent-start")] = remote.Refused("codex has no login on box-1")
    assert json.loads(run(tmp_path, "--json", agents=["codex@box-1"]).output)["swarm"] == "ab12cd"


def test_no_member_started_is_a_failure_in_json_too(world, tmp_path):
    world.answers[("box-1", "agent-start")] = remote.Refused("codex has no login on box-1")
    assert run(tmp_path, "--json", agents=["codex@box-1"]).exit_code == 1


def test_a_member_on_this_machines_own_name_starts_here(world, tmp_path):
    run(tmp_path, agents=["claude@mac", "codex"])
    assert (len(world.here), world.asked) == (2, [])


def test_one_machine_keeps_plain_addresses(world, tmp_path):
    run(tmp_path, agents=["claude", "codex"])
    assert world.here[0][0].by == "claude:c1"


@pytest.mark.parametrize("options", [["--create"]], ids=["create-without-a-machine"])
def test_create_needs_a_machine_to_rent(world, tmp_path, options):
    assert run(tmp_path, *options, agents=["claude"]).exit_code == 2


def test_members_elsewhere_need_the_relay(world, tmp_path, monkeypatch):
    monkeypatch.setattr(router, "node_name", lambda: None)
    assert "@NODE needs the relay" in run(tmp_path).output


def test_a_swarm_across_machines_asks_whether_boxes_can_be_rented(world, tmp_path):
    run(tmp_path, yes=False)
    assert world.asked_rentable == 1


def test_a_swarm_on_a_machine_without_boxes_asks_nothing_of_the_network(world, tmp_path):
    run(tmp_path, agents=["claude"], yes=False)
    assert world.asked_rentable == 0


def test_a_lead_on_a_machine_that_can_rent_reads_how_to(world, tmp_path):
    world.rentable = True
    assert "one-conv live box create NAME [NAME...] --yes" in run(tmp_path, yes=False).output


def test_uncommitted_files_are_named_before_the_start(world, tmp_path):
    world.dirty = 1
    assert "1 uncommitted file stays on this machine" in run(tmp_path, yes=False).output


# --- live stop ---


@pytest.fixture
def running(world, monkeypatch):
    """Swarm ab12cd as this machine recorded it: one member here, two on box-1, one on box-2; and one other agent."""
    killed = []
    monkeypatch.setattr(spawn, "stop", lambda row: killed.append(row.tmux) or True)
    for name, address in (("swarm-ab12cd-1-claude", "claude:lead"), ("box-1:swarm-ab12cd-2-codex", "box-1/codex:m2"),
                          ("box-1:claude-hired", "box-1/claude:m3"), ("box-2:swarm-ab12cd-4-claude", "box-2/claude:m4")):
        spawn.record(spawn.Spawned(name, "claude", "/w", address, "mac/claude:c1", 5.0, None, "ab12cd"))
    spawn.record(spawn.Spawned("codex-other", "codex", "/w", "codex:other", started=6.0))
    world.killed = killed
    return world


def stop(*arguments):
    return CliRunner().invoke(build_live_group(["one-conv"]), ["stop", *arguments])


def test_stop_of_an_agent_elsewhere_asks_its_machine(running):
    stop("box-1/codex:m2", "--yes")
    assert running.asked == [("box-1", "agent-stop", {"tmux": "swarm-ab12cd-2-codex", "started": 5.0})]


def test_stop_of_an_agent_elsewhere_kills_nothing_here(running):
    stop("box-1/codex:m2", "--yes")
    assert running.killed == []


def test_stop_by_the_recorded_name_reaches_the_agent_elsewhere(running):
    stop("box-1:claude-hired", "--yes")
    assert running.asked[0][2]["tmux"] == "claude-hired"


def test_stop_says_on_which_machine_it_stopped(running):
    running.answers[("box-1", "agent-stop")] = {"stopped": [{"tmux": "swarm-ab12cd-2-codex", "was_running": True}]}
    assert stop("box-1/codex:m2", "--yes").output == "stopped box-1/codex:m2 (tmux session swarm-ab12cd-2-codex on box-1)\n"


def test_stop_of_this_machines_own_full_address_stops_here(running):
    stop("mac/claude:lead", "--yes")
    assert running.killed == ["swarm-ab12cd-1-claude"]


def test_stop_of_an_agent_this_machine_did_not_start_asks_its_machine_by_address(running):
    running.answers[("box-3", "agent-stop")] = {"stopped": [{"tmux": "x", "was_running": True}]}
    stop("box-3/claude:9f2c", "--yes")
    assert running.asked == [("box-3", "agent-stop", {"address": "box-3/claude:9f2c"})]


def test_stop_of_an_address_its_machine_does_not_know_fails(running):
    assert stop("box-3/claude:9f2c", "--yes").exit_code == 1


def test_a_machine_that_does_not_answer_keeps_its_agent_recorded(running):
    running.answers[("box-1", "agent-stop")] = remote.Unreachable("box-1 did not answer within 20s")
    stop("box-1/codex:m2", "--yes")
    assert "box-1:swarm-ab12cd-2-codex" in spawn.load_registry()


def test_a_machine_that_does_not_answer_is_named_as_not_stopped(running):
    running.answers[("box-1", "agent-stop")] = remote.Unreachable("box-1 did not answer within 20s")
    assert "not stopped: box-1/codex:m2: box-1 did not answer within 20s" in stop("box-1/codex:m2", "--yes").output


def test_a_machine_that_does_not_answer_makes_stop_fail(running):
    running.answers[("box-1", "agent-stop")] = remote.Unreachable("box-1 did not answer within 20s")
    assert stop("box-1/codex:m2", "--yes").exit_code == 1


def test_stop_swarm_ends_the_members_here(running):
    stop("--swarm", "ab12cd", "--yes")
    assert running.killed == ["swarm-ab12cd-1-claude"]


def test_stop_swarm_asks_every_machine_once_for_the_whole_swarm(running):
    stop("--swarm", "ab12cd", "--yes")
    assert sorted((node, fields) for node, _, fields in running.asked) == [("box-1", {"swarm": "ab12cd"}), ("box-2", {"swarm": "ab12cd"})]


def test_stop_swarm_forgets_the_members_elsewhere(running):
    stop("--swarm", "ab12cd", "--yes")
    assert sorted(spawn.load_registry()) == ["codex-other", "swarm-ab12cd-1-claude"]


def test_stop_swarm_from_a_members_machine_asks_the_machine_the_swarm_started_from(running, monkeypatch):
    monkeypatch.setattr(router, "node_name", lambda: "box-9")
    stop("--swarm", "ab12cd", "--yes")
    assert "mac" in [node for node, _, _ in running.asked]


def test_stop_swarm_previews_the_machines_it_would_ask(running):
    assert "would ask box-1, box-2 to stop the members of swarm ab12cd there" in stop("--swarm", "ab12cd").output


def test_stop_swarm_names_a_machine_that_kept_its_members(running):
    running.answers[("box-2", "agent-stop")] = remote.Unreachable("box-2 did not answer within 20s")
    assert "not stopped: swarm ab12cd on box-2: box-2 did not answer within 20s" in stop("--swarm", "ab12cd", "--yes").output


def test_stop_all_reaches_agents_elsewhere(running):
    stop("--all", "--yes")
    assert sorted(node for node, _, _ in running.asked) == ["box-1", "box-1", "box-2"]


@pytest.mark.parametrize(("states", "word"), [(True, "running"), (False, "ended"), (None, "unreachable")])
def test_the_listing_says_what_is_known_of_an_agent_elsewhere(running, monkeypatch, states, word):
    monkeypatch.setattr(spawn_remote, "states", lambda registry: dict.fromkeys(registry, states))
    line = next(line for line in stop().output.splitlines() if "box-2:swarm-ab12cd-4-claude" in line)
    assert line.split()[2] == word


def test_states_asks_each_machine_once(running):
    spawn_remote.states(spawn.load_registry())
    assert sorted(node for node, _, _ in running.asked) == ["box-1", "box-2"]


def test_states_knows_an_agent_its_machine_lists_as_running(running):
    running.answers[("box-1", "agents")] = {"rows": [{"tmux": "claude-hired", "started": 5.0, "running": True}]}
    assert spawn_remote.states(spawn.load_registry())["box-1:claude-hired"] is True


def test_states_takes_an_agent_its_machine_no_longer_lists_as_ended(running):
    running.answers[("box-1", "agents")] = {"rows": []}
    assert spawn_remote.states(spawn.load_registry())["box-1:claude-hired"] is False


def test_states_does_not_take_a_later_agent_of_the_same_name_for_this_one(running):
    running.answers[("box-1", "agents")] = {"rows": [{"tmux": "claude-hired", "started": 9.0, "running": True}]}
    assert spawn_remote.states(spawn.load_registry())["box-1:claude-hired"] is False


def test_states_knows_nothing_of_a_machine_that_did_not_answer(running):
    running.answers[("box-2", "agents")] = remote.Unreachable("cut")
    assert spawn_remote.states(spawn.load_registry())["box-2:swarm-ab12cd-4-claude"] is None


def test_states_takes_the_agents_of_a_machine_gone_from_the_relay_as_ended(running):
    running.answers[("box-2", "agents")] = remote.Gone("box-2 is no longer on the relay")
    assert spawn_remote.states(spawn.load_registry())["box-2:swarm-ab12cd-4-claude"] is False
