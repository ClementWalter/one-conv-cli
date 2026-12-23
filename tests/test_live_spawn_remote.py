"""Agents on other machines: what a machine's bridge does for a request, and what the asking machine records."""

import json
import subprocess

import pytest

from one_conv.live import box_create, nodes, remote, router, spawn, spawn_remote, swarm_control
from one_conv.live.model import LiveSession


@pytest.fixture
def box(monkeypatch, tmp_path):
    """This machine as node `box-1`, with a tmux whose sessions and screens the test sets."""
    monkeypatch.setattr(router, "node_name", lambda: "box-1")
    monkeypatch.setattr(router, "list_all", lambda harness=None: [])
    monkeypatch.setattr(spawn_remote.shutil, "which", lambda program: f"/bin/{program}")

    class Tmux:
        def __init__(self):
            self.screens, self.killed, self.pressed, self.started = {}, [], [], []

        def run(self, *args):
            if args[0] == "kill-session":
                self.killed.append(args[-1].lstrip("="))
                self.screens.pop(args[-1].lstrip("="), None)
            return subprocess.CompletedProcess(args, 0, "", "")

        def start(self, name, cwd, command):
            self.started.append((name, cwd, command))
            self.screens[name] = "starting"
    tmux = Tmux()
    monkeypatch.setattr(spawn, "_tmux", tmux.run)
    monkeypatch.setattr(spawn, "start", tmux.start)
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: name in tmux.screens)
    monkeypatch.setattr(spawn, "screen", lambda name, lines=15: "\n".join(tmux.screens[name].splitlines()[-lines:]))
    monkeypatch.setattr(spawn, "attached", lambda name: False)
    monkeypatch.setattr(spawn, "press", lambda name, key: tmux.pressed.append((name, key)))
    tmux.cwd = str(tmp_path)
    return tmux


def _registers(monkeypatch, box, harness="cursor", ident="k9"):
    monkeypatch.setattr(router.ADAPTERS[harness], "list_sessions",
                        lambda: [LiveSession(harness, ident, box.cwd)] if box.started else [])


def _start(box, **fields):
    return spawn_remote.handle({"kind": "agent-start", "harness": "cursor", "brief": "review", "cwd": box.cwd,
                                "wait": 0, **fields}, "mac/claude:c1")


def test_a_started_agent_answers_with_the_address_other_machines_write_to(monkeypatch, box):
    _registers(monkeypatch, box)
    assert _start(box)["address"] == "box-1/cursor:k9"


def test_a_started_agent_is_recorded_on_its_machine_with_its_swarm(monkeypatch, box):
    _registers(monkeypatch, box)
    _start(box, swarm="ab12cd", tmux="swarm-ab12cd-2-cursor")
    assert spawn.load_registry()["swarm-ab12cd-2-cursor"].swarm == "ab12cd"


def test_a_started_agent_is_recorded_with_the_address_that_asked(monkeypatch, box):
    _registers(monkeypatch, box)
    answer = _start(box)
    assert spawn.load_registry()[answer["tmux"]].by == "mac/claude:c1"


def test_a_started_agent_is_recorded_with_the_start_time_the_asker_knows_it_by(monkeypatch, box):
    _registers(monkeypatch, box)
    answer = _start(box, started=1234.5)
    assert spawn.load_registry()[answer["tmux"]].started == 1234.5


def test_an_agent_is_started_in_the_folder_the_request_names(monkeypatch, box):
    _registers(monkeypatch, box)
    _start(box)
    assert box.started[0][1] == box.cwd


def test_an_agent_that_does_not_register_is_an_answer_with_its_screen(monkeypatch, box):
    monkeypatch.setattr(router.ADAPTERS["cursor"], "list_sessions", lambda: [])
    assert _start(box)["screen"] == "starting"


def test_an_agent_that_does_not_register_stays_recorded_on_its_machine(monkeypatch, box):
    monkeypatch.setattr(router.ADAPTERS["cursor"], "list_sessions", lambda: [])
    assert _start(box)["tmux"] in spawn.load_registry()


def test_an_agent_that_does_not_register_says_on_which_machine(monkeypatch, box):
    monkeypatch.setattr(router.ADAPTERS["cursor"], "list_sessions", lambda: [])
    assert "is still running on box-1 but did not register" in _start(box)["error"]


def test_a_start_waits_no_longer_than_it_is_asked_to(monkeypatch, box):
    waits = []
    monkeypatch.setattr(spawn, "start_agent", lambda harness, command, cwd, name, wait, *a, **kw: waits.append(wait) or (
        spawn.Spawned(name, harness, cwd), LiveSession(harness, "k9", cwd)))
    _start(box, wait=0)
    assert waits == [0.0]


@pytest.mark.parametrize(("fields", "reason"), [
    ({"harness": "vim"}, "cannot start 'vim' sessions"),
    ({"cwd": "/no/such/folder"}, "is not a folder on box-1"),
    ({"harness": "omp", "mode": "auto"}, "omp has no auto mode"),
], ids=["unknown-harness", "missing-folder", "mode-the-harness-lacks"])
def test_a_start_that_cannot_work_is_refused(box, fields, reason):
    with pytest.raises(remote.Refused, match=reason):
        _start(box, **fields)


def test_a_missing_harness_is_refused_with_the_command_that_installs_it(monkeypatch, box):
    monkeypatch.setattr(spawn_remote.shutil, "which", lambda program: None if program == "agent" else "/bin/tmux")
    with pytest.raises(remote.Refused, match="`agent` is not installed on box-1: `one-conv live box check box-1 --repair`"):
        _start(box)


@pytest.mark.parametrize("fields", [{"brief": ""}, {"args": "--model x"}, {"tmux": "a:b"}, {"tmux": "../x"}],
                         ids=["no-brief", "args-not-a-list", "pointer-name", "path"])
def test_a_start_that_cannot_be_read_is_an_error(box, fields):
    with pytest.raises(ValueError):
        _start(box, **fields)


def test_an_agent_without_a_login_is_refused_with_its_machine(monkeypatch, box):
    monkeypatch.setattr(spawn, "start_agent", lambda *a, **kw: (_ for _ in ()).throw(
        spawn.NoLogin("claude has no login on this machine, so the agent was stopped: log it in with `claude auth login`")))
    with pytest.raises(remote.Refused, match="claude has no login on box-1"):
        _start(box, harness="claude")


def test_an_unknown_request_is_an_error(box):
    with pytest.raises(ValueError):
        spawn_remote.handle({"kind": "agent-shell"}, "mac/user")


@pytest.fixture
def accepted(tmp_path):
    """The user accepted Claude Code's warning about running without permission prompts on this machine."""
    settings = tmp_path / "claude-config" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"skipDangerousModePermissionPrompt": True}))


def test_claude_in_yolo_mode_is_refused_on_a_machine_whose_user_never_accepted_it(box):
    with pytest.raises(remote.Refused, match="never allowed to run with --dangerously-skip-permissions on box-1"):
        _start(box, harness="claude", mode="yolo")


def test_a_start_refused_for_its_mode_starts_nothing(box):
    with pytest.raises(remote.Refused):
        _start(box, harness="claude", mode="yolo")
    assert box.started == []


def test_claude_in_yolo_mode_starts_on_a_machine_whose_user_accepted_it(monkeypatch, box, accepted):
    _registers(monkeypatch, box, "claude")
    assert _start(box, harness="claude", mode="yolo")["address"] == "box-1/claude:k9"


def test_claude_in_auto_mode_starts_on_a_machine_that_never_accepted_yolo_mode(monkeypatch, box):
    _registers(monkeypatch, box, "claude")
    assert _start(box, harness="claude", mode="auto")["state"] == "registered"


def _check(**fields):
    return spawn_remote.handle({"kind": "agent-check", "harness": "claude", "mode": "yolo", **fields}, "mac/claude:c1")


def test_a_machine_says_before_any_start_that_its_user_never_accepted_yolo_mode(box):
    assert _check()["refusal"].startswith("Claude Code was never allowed to run with --dangerously-skip-permissions on box-1")


def test_a_machine_whose_user_accepted_yolo_mode_has_no_refusal(box, accepted):
    assert _check()["refusal"] == ""


@pytest.mark.parametrize("fields", [{"mode": "auto"}, {"mode": "ask"}, {"harness": "codex"}], ids=["auto", "ask", "codex"])
def test_a_start_without_a_first_time_warning_has_no_refusal(box, fields):
    assert _check(**fields)["refusal"] == ""


def test_a_flag_among_the_arguments_counts_like_the_mode(box):
    assert _check(mode="ask", args=["--dangerously-skip-permissions"])["refusal"] != ""


def test_a_check_starts_nothing(box):
    _check()
    assert box.started == []


@pytest.mark.parametrize("fields", [{"harness": "vim"}, {"harness": "omp", "mode": "auto"}], ids=["unknown-harness", "mode-it-lacks"])
def test_a_check_of_a_start_that_cannot_work_is_refused(box, fields):
    with pytest.raises(remote.Refused):
        _check(**fields)


def test_a_check_that_cannot_be_read_is_an_error(box):
    with pytest.raises(ValueError):
        _check(args="--model x")


@pytest.fixture
def members(box):
    """Two members of swarm ab12cd and one other agent run here; one more member was hired onto box-2."""
    for name, swarm_id in (("swarm-ab12cd-2-claude", "ab12cd"), ("claude-hired", "ab12cd"), ("codex-other", "")):
        spawn.record(spawn.Spawned(name, "claude", "/w", f"claude:{name}", "mac/claude:c1", swarm=swarm_id, started=1.0))
        box.screens[name] = "\n".join(f"line {n}" for n in range(1, 31))
    spawn.record(spawn.Spawned("box-2:claude-far", "claude", "/w", "box-2/claude:far", swarm="ab12cd", started=2.0))
    box.screens["users-own-session"] = "private"
    return box


def test_stop_ends_the_named_agent(members):
    spawn_remote.handle({"kind": "agent-stop", "tmux": "claude-hired"}, "mac/user")
    assert members.killed == ["claude-hired"]


def test_stop_says_the_agent_was_running(members):
    answer = spawn_remote.handle({"kind": "agent-stop", "tmux": "claude-hired"}, "mac/user")
    assert answer["stopped"] == [{"tmux": "claude-hired", "started": 1.0, "address": "box-1/claude:claude-hired",
                                  "was_running": True}]


@pytest.mark.parametrize("name", ["users-own-session", "box-2:claude-far", ""],
                         ids=["session-spawn-did-not-start", "agent-of-another-machine", "no-name"])
def test_stop_never_kills_a_session_spawn_did_not_record_here(members, name):
    spawn_remote.handle({"kind": "agent-stop", "tmux": name}, "mac/user")
    assert members.killed == []


def test_stop_leaves_the_agent_that_took_the_session_name_since(members):
    spawn_remote.handle({"kind": "agent-stop", "tmux": "claude-hired", "started": 0.5}, "mac/user")
    assert members.killed == []


def test_press_refuses_a_pointer_to_the_agent_that_had_the_name_before(members):
    with pytest.raises(remote.Refused, match="is another agent now"):
        spawn_remote.handle({"kind": "agent-press", "tmux": "claude-hired", "started": 0.5, "key": "Escape"}, "mac/user")


def test_stop_of_a_swarm_ends_its_members_here_only(members):
    spawn_remote.handle({"kind": "agent-stop", "swarm": "ab12cd"}, "mac/user")
    assert sorted(members.killed) == ["claude-hired", "swarm-ab12cd-2-claude"]


def test_stop_of_a_swarm_names_the_machines_it_hired_onto_and_started_from(members):
    assert spawn_remote.handle({"kind": "agent-stop", "swarm": "ab12cd"}, "mac/user")["elsewhere"] == ["box-2", "mac"]


@pytest.mark.parametrize("kind", ["agent-screen", "agent-press"])
@pytest.mark.parametrize("name", ["users-own-session", "box-2:claude-far", ""],
                         ids=["session-spawn-did-not-start", "agent-of-another-machine", "no-name"])
def test_a_session_spawn_did_not_record_here_is_refused(members, kind, name):
    with pytest.raises(remote.Refused, match="was not started by `live spawn` on box-1"):
        spawn_remote.handle({"kind": kind, "tmux": name, "key": "Escape"}, "mac/user")


def test_screen_shows_what_the_agent_shows(members):
    answer = spawn_remote.handle({"kind": "agent-screen", "tmux": "claude-hired", "lines": 2}, "mac/user")
    assert answer["screen"] == "line 29\nline 30"


@pytest.mark.parametrize("key", ["Enter", "y", "C-c", None])
def test_press_takes_no_key_that_could_approve_or_type(members, key):
    with pytest.raises(remote.Refused, match="only Escape"):
        spawn_remote.handle({"kind": "agent-press", "tmux": "claude-hired", "key": key}, "mac/user")


def test_press_refuses_a_prompt_with_escape(members):
    spawn_remote.handle({"kind": "agent-press", "tmux": "claude-hired", "key": "Escape"}, "mac/user")
    assert members.pressed == [("claude-hired", "Escape")]


def test_press_holds_the_registry_so_the_session_cannot_change_hands_first(members, monkeypatch):
    held = []

    def press(name, key):
        with spawn.registry_path().with_name("spawned.lock").open("a") as other:
            try:
                spawn.fcntl.flock(other, spawn.fcntl.LOCK_EX | spawn.fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
    monkeypatch.setattr(spawn, "press", press)
    spawn_remote.handle({"kind": "agent-press", "tmux": "claude-hired", "key": "Escape"}, "mac/user")
    assert held == [True]


def _listed(**fields):
    return spawn_remote.handle({"kind": "agents", **fields}, "mac/user")


def test_agents_lists_the_swarms_members_on_this_machine(members):
    rows = _listed(swarm="ab12cd")["rows"]
    assert sorted(row["tmux"] for row in rows if row["node"] == "box-1") == ["claude-hired", "swarm-ab12cd-2-claude"]


def test_agents_lists_every_recorded_agent_without_a_swarm(members):
    assert len(_listed()["rows"]) == 4


def test_agents_gives_addresses_other_machines_write_to(members):
    assert _listed(swarm="ab12cd")["rows"][0]["address"] == "box-1/claude:swarm-ab12cd-2-claude"


def test_agents_names_the_machine_of_a_member_hired_elsewhere_and_nothing_else(members):
    assert [row for row in _listed(swarm="ab12cd")["rows"] if row["node"] != "box-1"] == [
        {"tmux": "box-2:claude-far", "node": "box-2", "swarm": "ab12cd"}]


def test_agents_never_lists_a_session_spawn_did_not_record(members):
    assert "users-own-session" not in [row["tmux"] for row in _listed()["rows"]]


def test_agents_says_an_ended_agent_is_not_running(members):
    del members.screens["claude-hired"]
    assert {row["tmux"]: row.get("running") for row in _listed(swarm="ab12cd")["rows"]}["claude-hired"] is False


def test_agents_carries_no_screen_unless_asked(members):
    assert _listed(swarm="ab12cd")["rows"][0]["screen"] == ""


def test_agents_says_an_agent_waits_on_a_prompt_without_showing_its_screen(members):
    members.screens["swarm-ab12cd-2-claude"] = "token=canary-9f2c\nDo you want to proceed?\n❯ 1. Yes\n  2. No\nEsc to cancel"
    row = _listed(swarm="ab12cd")["rows"][0]
    assert (row["prompt"], "canary" in json.dumps(row)) == (True, False)


def test_agents_says_why_an_agent_cannot_take_a_turn(members):
    members.screens["swarm-ab12cd-2-claude"] = "❯ say hi\n  ⎿  Not logged in · Please run /login\n❯ \n  Not logged in · run /login"
    assert _listed(swarm="ab12cd")["rows"][0]["trouble"] == "claude has no login on box-1: log it in with `claude auth login`"


def test_agents_carries_the_foot_of_each_screen(members):
    assert _listed(swarm="ab12cd", lines=500)["rows"][0]["screen"].splitlines()[0] == "line 19"


def test_agents_marks_a_screen_that_changed_above_the_lines_it_carries(members):
    before = _listed(swarm="ab12cd", lines=2)["rows"][0]["mark"]
    members.screens["swarm-ab12cd-2-claude"] = "changed\n" + members.screens["swarm-ab12cd-2-claude"]
    assert _listed(swarm="ab12cd", lines=2)["rows"][0]["mark"] != before


def test_a_machine_nobody_watches_has_no_active_time(members):
    assert _listed(swarm="ab12cd")["active_ago"] is None


def test_a_watcher_that_says_the_swarm_works_is_remembered(members):
    _listed(swarm="ab12cd", active=True)
    assert spawn_remote.active_ago() < 5


@pytest.mark.parametrize(("address", "node", "full"), [
    ("claude:c1", "mac", "mac/claude:c1"), ("box-1/claude:c1", "mac", "box-1/claude:c1"), ("claude:c1", "", "claude:c1"),
    ("", "mac", "")], ids=["local", "already-full", "no-relay", "none"])
def test_qualify(address, node, full):
    assert spawn_remote.qualify(address, node) == full


@pytest.mark.parametrize(("address", "local"), [("box-1/claude:c1", "claude:c1"), ("box-2/claude:c1", "box-2/claude:c1"),
                                                ("claude:c1", "claude:c1")], ids=["own-node", "other-node", "plain"])
def test_local_address(box, address, local):
    assert spawn_remote.local_address(address) == local


# --- the machine that asks ---


@pytest.fixture
def mac(monkeypatch):
    """This machine as node `mac`; `asked` are the requests it sent, `answers[(node, kind)]` what comes back."""
    monkeypatch.setattr(router, "node_name", lambda: "mac")
    monkeypatch.setattr(router, "list_all", lambda harness=None: [])

    class Relay:
        def __init__(self):
            self.asked, self.answers = [], {}

        def call(self, node, kind, timeout=60, **fields):
            self.asked.append((node, kind, fields))
            answer = self.answers.get((node, kind), {})
            if isinstance(answer, Exception):
                raise answer
            return answer(fields) if callable(answer) else answer
    relay = Relay()
    monkeypatch.setattr(remote, "call", relay.call)
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: False)
    return relay


@pytest.fixture
def listed(mac, monkeypatch):
    """The relay lists box-1 as on and box-2 as off; `mac` has no box of its own."""
    monkeypatch.setattr(box_create, "relay", lambda: None)
    monkeypatch.setattr(nodes, "listed", lambda hub: [{"node": "box-1", "online": True}, {"node": "box-2", "online": False}])
    return mac


def test_a_machine_that_is_on_says_itself_whether_its_user_accepted_the_mode(listed):
    listed.answers[("box-1", "agent-check")] = {"refusal": "never allowed on box-1"}
    assert spawn_remote.unaccepted_mode("box-1", "claude", [], "yolo") == "never allowed on box-1"


def test_a_machine_is_asked_with_the_harness_arguments_and_mode_of_the_start(listed):
    spawn_remote.unaccepted_mode("box-1", "claude", ["--model", "opus"], "yolo")
    assert listed.asked == [("box-1", "agent-check", {"harness": "claude", "args": ["--model", "opus"], "mode": "yolo"})]


def test_a_machine_whose_user_accepted_the_mode_is_no_refusal(listed):
    listed.answers[("box-1", "agent-check")] = {"refusal": ""}
    assert spawn_remote.unaccepted_mode("box-1", "claude", [], "yolo") == ""


def test_a_machine_that_is_off_is_not_asked(listed):
    spawn_remote.unaccepted_mode("box-2", "claude", [], "yolo")
    assert listed.asked == []


def test_a_preview_asks_no_machine(listed):
    spawn_remote.unaccepted_mode("box-1", "claude", [], "yolo", ask=False)
    assert listed.asked == []


@pytest.fixture
def renting(listed, monkeypatch, tmp_path):
    """box-9 would be rented by this machine or, with `broker`, by another one; `accepted` is what the user allowed here."""
    def rent(accepted, broker=""):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        (tmp_path / "settings.json").write_text(json.dumps({"skipDangerousModePermissionPrompt": accepted}))
        monkeypatch.setattr(box_create, "logged_in", lambda: not broker)
        monkeypatch.setattr(remote, "broker", lambda node="": broker)
        return listed
    return rent


def test_a_machine_to_rent_is_allowed_what_this_one_is(renting):
    renting(accepted=True)
    assert spawn_remote.unaccepted_mode("box-9", "claude", [], "yolo", create=True) == ""


@pytest.mark.parametrize("ask", [True, False], ids=["start", "preview"])
def test_a_machine_to_rent_is_refused_what_was_never_accepted_here(renting, ask):
    renting(accepted=False)
    assert spawn_remote.unaccepted_mode("box-9", "claude", [], "yolo", create=True, ask=ask).startswith(
        "box-9 would be a new machine, allowed what this one is. Claude Code was never allowed to run with")


def test_the_machine_that_rents_says_what_the_new_one_is_allowed(renting):
    renting(accepted=True, broker="desk").answers[("desk", "agent-check")] = {"refusal": "never allowed on desk"}
    assert spawn_remote.unaccepted_mode("box-9", "claude", [], "yolo", create=True) == "never allowed on desk"


def test_an_unknown_machine_nobody_would_rent_is_left_to_the_plan(listed):
    assert spawn_remote.unaccepted_mode("box-9", "claude", [], "yolo") == ""


def test_a_box_of_this_machine_that_left_the_relay_is_not_a_new_machine(listed, monkeypatch):
    from one_conv.live import box as boxes
    monkeypatch.setattr(boxes, "load", lambda: {"box-9": object()})
    assert spawn_remote.unaccepted_mode("box-9", "claude", [], "yolo", create=True) == ""


@pytest.mark.parametrize(("harness", "mode"), [("codex", "yolo"), ("claude", "auto"), ("claude", "ask"), ("omp", "auto")],
                         ids=["codex-yolo", "claude-auto", "claude-ask", "mode-it-lacks"])
def test_a_start_without_a_first_time_warning_asks_nobody(listed, harness, mode):
    spawn_remote.unaccepted_mode("box-1", harness, [], mode)
    assert listed.asked == []


@pytest.mark.parametrize("answer", [remote.Refused("unknown agent request 'agent-check'"), remote.Unreachable("no answer"),
                                    {"refusal": 7}, {}], ids=["older-one-conv", "silent", "not-text", "empty"])
def test_a_machine_that_cannot_say_is_left_to_refuse_at_the_start(listed, answer):
    listed.answers[("box-1", "agent-check")] = answer
    assert spawn_remote.unaccepted_mode("box-1", "claude", [], "yolo") == ""


def test_a_relay_that_does_not_answer_is_no_refusal(listed, monkeypatch):
    monkeypatch.setattr(nodes, "listed", lambda hub: (_ for _ in ()).throw(OSError("down")))
    assert spawn_remote.unaccepted_mode("box-1", "claude", [], "yolo") == ""


def _ask_start(swarm_id=""):
    return spawn_remote.start("box-1", "claude", [], "brief", "/w", "yolo", "mac/claude:c1", swarm_id, "claude-w-1a2b", 60)


REGISTERED = {"node": "box-1", "tmux": "claude-w-1a2b", "address": "box-1/claude:new", "state": "registered", "screen": ""}


def test_start_tells_the_other_machine_the_start_time_it_records(mac):
    mac.answers[("box-1", "agent-start")] = REGISTERED
    _ask_start()
    assert mac.asked[0][2]["started"] == spawn.load_registry()["box-1:claude-w-1a2b"].started


def test_start_refuses_a_name_this_machine_already_points_at(mac):
    spawn.record(spawn.Spawned("box-1:claude-w-1a2b", "claude", "/w", "box-1/claude:first", started=1.0))
    with pytest.raises(spawn.NameTaken):
        _ask_start()
    assert mac.asked == []


def test_a_refused_name_keeps_the_agent_that_has_it(mac):
    spawn.record(spawn.Spawned("box-1:claude-w-1a2b", "claude", "/w", "box-1/claude:first", started=1.0))
    with pytest.raises(spawn.NameTaken):
        _ask_start()
    assert spawn.load_registry()["box-1:claude-w-1a2b"].address == "box-1/claude:first"


def test_a_start_answered_after_a_listing_dropped_its_row_is_recorded_again(mac):
    mac.answers[("box-1", "agent-start")] = lambda fields: spawn_remote.forget(
        {"box-1:claude-w-1a2b": fields["started"]}) or REGISTERED
    _ask_start()
    assert "box-1:claude-w-1a2b" in spawn.load_registry()


def test_start_asks_the_other_machine_under_the_name_this_one_chose(mac):
    mac.answers[("box-1", "agent-start")] = REGISTERED
    _ask_start()
    assert mac.asked[0][2]["tmux"] == "claude-w-1a2b"


def test_start_records_a_pointer_with_the_agents_address(mac):
    mac.answers[("box-1", "agent-start")] = REGISTERED
    _ask_start()
    assert spawn.load_registry()["box-1:claude-w-1a2b"].address == "box-1/claude:new"


def test_a_refused_start_leaves_no_pointer(mac):
    mac.answers[("box-1", "agent-start")] = remote.Refused("claude has no login on box-1")
    with pytest.raises(remote.Refused):
        _ask_start()
    assert spawn.load_registry() == {}


def test_a_late_answer_does_not_overwrite_the_agent_that_took_the_name_since(mac):
    def answer(fields):
        with spawn.changing() as registry:
            registry["box-1:claude-w-1a2b"] = spawn.Spawned("box-1:claude-w-1a2b", "claude", "/w", "box-1/claude:later",
                                                            started=fields["started"] + 10)
        return REGISTERED
    mac.answers[("box-1", "agent-start")] = answer
    _ask_start()
    assert spawn.load_registry()["box-1:claude-w-1a2b"].address == "box-1/claude:later"


def test_an_unanswered_start_keeps_its_pointer_since_the_agent_may_run(mac):
    mac.answers[("box-1", "agent-start")] = remote.Unreachable("box-1 did not answer")
    with pytest.raises(remote.Unreachable):
        _ask_start()
    assert "box-1:claude-w-1a2b" in spawn.load_registry()


def test_an_agent_that_did_not_register_there_raises_with_its_screen(mac):
    mac.answers[("box-1", "agent-start")] = {**REGISTERED, "address": "", "state": "running", "screen": "Trust this folder?"}
    with pytest.raises(spawn.NotRegistered) as raised:
        _ask_start()
    assert raised.value.screen == "Trust this folder?"


def test_an_agent_that_did_not_register_there_says_where(mac):
    mac.answers[("box-1", "agent-start")] = {**REGISTERED, "address": "", "state": "exited"}
    with pytest.raises(spawn.NotRegistered, match="claude exited on box-1 but did not register"):
        _ask_start()


@pytest.fixture
def pointers(mac):
    """A swarm with one member here, two on box-1 and one on box-2."""
    for name, address in (("swarm-ab12cd-1-claude", "claude:lead"), ("box-1:swarm-ab12cd-2-claude", "box-1/claude:m2"),
                          ("box-1:swarm-ab12cd-3-codex", "box-1/codex:m3"), ("box-2:swarm-ab12cd-4-claude", "box-2/claude:m4")):
        spawn.record(spawn.Spawned(name, "claude", "/w", address, "claude:boss", 5.0, None, "ab12cd"))
    return mac


def test_stop_asks_the_agents_machine_by_its_session_there(pointers):
    spawn_remote.stop(spawn.load_registry()["box-1:swarm-ab12cd-2-claude"])
    assert pointers.asked == [("box-1", "agent-stop", {"tmux": "swarm-ab12cd-2-claude", "started": 5.0})]


def test_stop_forgets_the_pointer(pointers):
    spawn_remote.stop(spawn.load_registry()["box-1:swarm-ab12cd-2-claude"])
    assert "box-1:swarm-ab12cd-2-claude" not in spawn.load_registry()


def test_stop_says_whether_the_agent_was_running(pointers):
    pointers.answers[("box-1", "agent-stop")] = {"stopped": [{"tmux": "swarm-ab12cd-2-claude", "was_running": True}]}
    assert spawn_remote.stop(spawn.load_registry()["box-1:swarm-ab12cd-2-claude"]) is True


def test_stop_forgets_an_agent_whose_machine_left_the_relay(pointers):
    pointers.answers[("box-1", "agent-stop")] = remote.Gone("box-1 is no longer on the relay")
    spawn_remote.stop(spawn.load_registry()["box-1:swarm-ab12cd-2-claude"])
    assert "box-1:swarm-ab12cd-2-claude" not in spawn.load_registry()


@pytest.mark.parametrize("error", [remote.Unreachable("no answer"), remote.Refused("box-1 does not accept this request")],
                         ids=["no-answer", "refused"])
def test_stop_keeps_the_pointer_of_an_agent_that_may_still_run(pointers, error):
    pointers.answers[("box-1", "agent-stop")] = error
    with pytest.raises(type(error)):
        spawn_remote.stop(spawn.load_registry()["box-1:swarm-ab12cd-2-claude"])
    assert "box-1:swarm-ab12cd-2-claude" in spawn.load_registry()


def test_stop_swarm_asks_each_machine_once(pointers):
    swarm_control.act(swarm_control.STOP, "ab12cd")
    assert sorted(node for node, _, _ in pointers.asked) == ["box-1", "box-2"]


def test_stop_swarm_follows_the_machines_a_member_hired_onto(pointers):
    pointers.answers[("box-1", "agent-stop")] = {"stopped": [], "elsewhere": ["box-3", "mac"]}
    swarm_control.act(swarm_control.STOP, "ab12cd")
    assert sorted(node for node, _, _ in pointers.asked) == ["box-1", "box-2", "box-3"]


def test_stop_swarm_returns_what_each_machine_stopped(pointers):
    pointers.answers[("box-2", "agent-stop")] = {"stopped": [{"tmux": "swarm-ab12cd-4-claude", "address": "box-2/claude:m4",
                                                              "was_running": True}]}
    stopped = swarm_control.act(swarm_control.STOP, "ab12cd").agents
    assert [item for item in stopped if item["node"] == "box-2"] == [{"tmux": "box-2:swarm-ab12cd-4-claude", "node": "box-2",
                                                                      "address": "box-2/claude:m4", "was_running": True}]


def test_stop_swarm_forgets_an_agent_the_machine_stopped_that_this_one_did_not_know(pointers):
    spawn.record(spawn.Spawned("box-2:claude-hired", "claude", "/w", "", started=7.0, swarm=""))
    pointers.answers[("box-2", "agent-stop")] = {"stopped": [{"tmux": "claude-hired", "started": 7.0, "was_running": True}]}
    swarm_control.act(swarm_control.STOP, "ab12cd")
    assert "box-2:claude-hired" not in spawn.load_registry()


def test_stop_swarm_forgets_the_pointers_of_a_machine_that_stopped(pointers):
    swarm_control.act(swarm_control.STOP, "ab12cd")
    assert not [name for name in spawn.load_registry() if name.startswith("box-1:")]


def test_stop_swarm_keeps_the_pointer_of_an_agent_started_while_it_asked(pointers):
    pointers.answers[("box-1", "agent-stop")] = lambda fields: spawn.record(spawn.Spawned(
        "box-1:claude-late", "claude", "/w", "", started=9.0, swarm="ab12cd")) or {"stopped": []}
    swarm_control.act(swarm_control.STOP, "ab12cd")
    assert "box-1:claude-late" in spawn.load_registry()


def test_stop_swarm_names_the_machines_it_did_not_ask(pointers, monkeypatch):
    monkeypatch.setattr(spawn_remote, "MAX_NODES", 1)
    assert "more than 1 machines" in list(swarm_control.act(swarm_control.STOP, "ab12cd").failed.values())[0]


def test_stop_swarm_names_a_machine_that_did_not_answer(pointers):
    pointers.answers[("box-1", "agent-stop")] = remote.Unreachable("box-1 did not answer within 20s")
    assert swarm_control.act(swarm_control.STOP, "ab12cd").failed == {("box-1", "ab12cd"): "box-1 did not answer within 20s"}


def test_stop_swarm_keeps_the_pointers_of_a_machine_that_did_not_answer(pointers):
    pointers.answers[("box-1", "agent-stop")] = remote.Unreachable("no answer")
    swarm_control.act(swarm_control.STOP, "ab12cd")
    assert "box-1:swarm-ab12cd-2-claude" in spawn.load_registry()


def _there(name, node="box-1", **fields):
    return {"tmux": name, "node": node, "harness": "claude", "cwd": "/w", "address": f"{node}/claude:{name}", "by": "",
            "started": 5.0, "swarm": "ab12cd", "running": True, "attached": False, "screen": "", "mark": "m1", "prompt": True,
            **fields}


BOX1 = {"node": "box-1", "rows": [_there("swarm-ab12cd-2-claude"), _there("swarm-ab12cd-3-codex")]}
BOX2 = {"node": "box-2", "rows": [_there("swarm-ab12cd-4-claude", "box-2")]}


def test_survey_lists_every_member_on_every_machine(pointers):
    pointers.answers.update({("box-1", "agents"): BOX1, ("box-2", "agents"): BOX2})
    assert len(spawn_remote.survey("ab12cd")[0]) == 4


def test_survey_shows_what_a_member_on_another_machine_shows(pointers):
    pointers.answers.update({("box-1", "agents"): BOX1, ("box-2", "agents"): BOX2})
    assert spawn_remote.survey("ab12cd")[1]["box-1:swarm-ab12cd-2-claude"] == spawn_remote.Look(True, False, "", "m1", True)


def test_survey_asks_for_no_screen_text(pointers):
    spawn_remote.survey("ab12cd")
    assert {fields["lines"] for _, _, fields in pointers.asked} == {0}


def test_survey_looks_at_a_member_on_this_machine_in_tmux(pointers):
    pointers.answers.update({("box-1", "agents"): BOX1, ("box-2", "agents"): BOX2})
    assert spawn_remote.survey("ab12cd")[1]["swarm-ab12cd-1-claude"] == spawn_remote.Look(False)


def test_survey_knows_nothing_of_members_whose_machine_did_not_answer(pointers):
    pointers.answers.update({("box-1", "agents"): remote.Unreachable("cut"), ("box-2", "agents"): BOX2})
    assert spawn_remote.survey("ab12cd")[1]["box-1:swarm-ab12cd-2-claude"] is None


def test_survey_keeps_the_members_of_a_machine_that_did_not_answer(pointers):
    pointers.answers.update({("box-1", "agents"): remote.Unreachable("cut"), ("box-2", "agents"): BOX2})
    spawn_remote.survey("ab12cd")
    assert "box-1:swarm-ab12cd-2-claude" in spawn.load_registry()


def test_survey_says_members_of_a_machine_that_left_the_relay_do_not_run(pointers):
    pointers.answers.update({("box-1", "agents"): remote.Gone("gone"), ("box-2", "agents"): BOX2})
    assert spawn_remote.survey("ab12cd")[1]["box-1:swarm-ab12cd-2-claude"] == spawn_remote.Look(False)


def test_survey_records_an_agent_a_member_hired_on_its_machine(pointers):
    pointers.answers.update({("box-1", "agents"): {"node": "box-1", "rows": [*BOX1["rows"], _there("claude-hired")]},
                             ("box-2", "agents"): BOX2})
    spawn_remote.survey("ab12cd")
    assert spawn.load_registry()["box-1:claude-hired"].swarm == "ab12cd"


def test_survey_forgets_a_member_that_was_stopped_on_its_machine(pointers):
    pointers.answers.update({("box-1", "agents"): {"node": "box-1", "rows": [_there("swarm-ab12cd-2-claude")]},
                             ("box-2", "agents"): BOX2})
    spawn_remote.survey("ab12cd")
    assert "box-1:swarm-ab12cd-3-codex" not in spawn.load_registry()


def test_survey_takes_the_address_a_member_registered_under_since(pointers):
    with spawn.changing() as registry:
        registry["box-1:swarm-ab12cd-2-claude"].address = ""
    pointers.answers.update({("box-1", "agents"): BOX1, ("box-2", "agents"): BOX2})
    spawn_remote.survey("ab12cd")
    assert spawn.load_registry()["box-1:swarm-ab12cd-2-claude"].address == "box-1/claude:swarm-ab12cd-2-claude"


def test_survey_takes_the_agent_that_replaced_a_member_under_its_name(pointers):
    pointers.answers.update({("box-2", "agents"): BOX2, ("box-1", "agents"): {"node": "box-1", "rows": [
        _there("swarm-ab12cd-2-claude", started=8.0, address="box-1/claude:second"), _there("swarm-ab12cd-3-codex")]}})
    spawn_remote.survey("ab12cd")
    assert spawn.load_registry()["box-1:swarm-ab12cd-2-claude"].address == "box-1/claude:second"


def test_survey_follows_a_machine_a_member_hired_onto(pointers):
    far = {"tmux": "box-3:claude-far", "node": "box-3", "swarm": "ab12cd"}
    pointers.answers.update({("box-1", "agents"): {"node": "box-1", "rows": [*BOX1["rows"], far]}, ("box-2", "agents"): BOX2,
                             ("box-3", "agents"): {"node": "box-3", "rows": [_there("claude-far", "box-3")]}})
    spawn_remote.survey("ab12cd")
    assert "box-3:claude-far" in spawn.load_registry()


def test_survey_does_not_ask_this_machine_about_itself(pointers):
    back = {"tmux": "mac:claude-back", "node": "mac", "swarm": "ab12cd"}
    pointers.answers.update({("box-1", "agents"): {"node": "box-1", "rows": [*BOX1["rows"], back]}, ("box-2", "agents"): BOX2})
    spawn_remote.survey("ab12cd")
    assert "mac" not in [node for node, _, _ in pointers.asked]


def test_survey_tells_each_machine_whether_the_swarm_still_works(pointers):
    spawn_remote.survey("ab12cd", active=True)
    assert all(fields["active"] is True for _, _, fields in pointers.asked)


def test_survey_keeps_a_member_whose_start_is_still_on_its_way(pointers):
    pointers.answers.update({("box-2", "agents"): BOX2, ("box-1", "agents"): lambda fields: spawn.record(spawn.Spawned(
        "box-1:claude-starting", "claude", "/w", "", swarm="ab12cd", started=9.0)) or BOX1})
    assert spawn_remote.survey("ab12cd")[1]["box-1:claude-starting"] is None


@pytest.fixture
def stopped_while_asked(pointers):
    """box-1 lists what ran there before a `stop --swarm` from here that ends while its listing is on its way."""
    def answer(rows):
        def listing(fields):
            swarm_control.act(swarm_control.STOP, "ab12cd")
            return {"node": "box-1", "rows": rows}
        pointers.answers.update({("box-1", "agents"): listing, ("box-2", "agents"): BOX2})
    return answer


def test_survey_does_not_bring_back_a_member_stopped_from_here_while_its_machine_was_asked(stopped_while_asked):
    stopped_while_asked(BOX1["rows"])
    spawn_remote.survey("ab12cd")
    assert not [name for name in spawn.load_registry() if name.startswith("box-1:")]


def test_survey_records_no_hired_agent_from_a_listing_older_than_a_stop(stopped_while_asked):
    stopped_while_asked([_there("claude-hired")])
    spawn_remote.survey("ab12cd")
    assert "box-1:claude-hired" not in spawn.load_registry()


def test_survey_lists_no_member_of_a_machine_stopped_while_it_was_asked(stopped_while_asked):
    stopped_while_asked(BOX1["rows"])
    assert [row.tmux for row in spawn_remote.survey("ab12cd")[0] if row.tmux.startswith("box-1:")] == []


def test_press_reaches_an_agent_on_another_machine(pointers):
    spawn_remote.press(spawn.load_registry()["box-1:swarm-ab12cd-2-claude"])
    assert pointers.asked == [("box-1", "agent-press", {"tmux": "swarm-ab12cd-2-claude", "started": 5.0, "key": "Escape"})]


def test_press_reports_a_machine_that_did_not_take_it(pointers):
    pointers.answers[("box-1", "agent-press")] = remote.Unreachable("cut")
    assert spawn_remote.press(spawn.load_registry()["box-1:swarm-ab12cd-2-claude"]) is False


# --- a login the machine refuses ---


@pytest.fixture
def registered_box(monkeypatch):
    """This machine registered box-1 and gives it Claude's token from a 1Password reference."""
    from types import SimpleNamespace

    from one_conv.live import box
    monkeypatch.setattr(box, "load", lambda: {"box-1": SimpleNamespace(
        env={"CLAUDE_CODE_OAUTH_TOKEN": "op://Vault/boxes/claude"}, op_account="team.example")})
    # The box still has every variable: nothing is given again.
    monkeypatch.setattr(box, "ensure_env", lambda item: False)


def test_renewal_names_the_variable_its_reference_and_its_account(registered_box):
    assert spawn_remote.renewal("box-1", "claude").startswith(
        "box-1 gets CLAUDE_CODE_OAUTH_TOKEN from op://Vault/boxes/claude in 1Password account team.example:")


def test_renewal_names_the_command_that_gives_the_box_the_value_again(registered_box):
    assert "`one-conv live box check box-1 --repair` gives the box its value again" in spawn_remote.renewal("box-1", "claude")


def test_renewal_of_a_harness_the_box_has_no_reference_for_says_where_to_look(registered_box):
    assert spawn_remote.renewal("box-1", "codex").startswith(
        "A box gets CODEX_ACCESS_TOKEN from a 1Password reference kept by the machine that registered it")


def test_renewal_on_a_machine_that_did_not_register_the_box_says_where_to_look(mac):
    assert "`one-conv live box ls` there" in spawn_remote.renewal("box-1", "claude")


@pytest.mark.parametrize("refusal", [
    "claude has no login on box-1: log it in with `claude auth login`. The agent was stopped.",
    "claude's login was refused on box-1 (API Error: 401): its token is invalid, expired or revoked.",
], ids=["no-login", "refused-login"])
def test_a_start_refused_for_its_login_says_what_to_renew(mac, registered_box, refusal):
    mac.answers[("box-1", "agent-start")] = remote.Refused(refusal)
    with pytest.raises(remote.Refused, match="box-1 gets CLAUDE_CODE_OAUTH_TOKEN from op://Vault/boxes/claude"):
        _ask_start()


def test_a_start_refused_for_another_reason_is_left_as_it_is(mac, registered_box):
    mac.answers[("box-1", "agent-start")] = remote.Refused("/w is not a folder on box-1")
    with pytest.raises(remote.Refused, match=r"^/w is not a folder on box-1$"):
        _ask_start()


def test_a_refused_login_reaches_the_asker_with_its_machine(monkeypatch, box):
    monkeypatch.setattr(spawn, "start_agent", lambda *a, **kw: (_ for _ in ()).throw(spawn.NoLogin(
        spawn.login_trouble("claude", "∷ Please run /login · API Error: 401 OAuth access token is invalid.\n❯ "))))
    with pytest.raises(remote.Refused, match=r"claude's login was refused on box-1 \(API Error: 401"):
        _start(box, harness="claude")


def test_stop_by_address_ends_the_agent_that_holds_it(members):
    spawn_remote.handle({"kind": "agent-stop", "address": "box-1/claude:claude-hired"}, "mac/user")
    assert members.killed == ["claude-hired"]


def test_stop_by_an_address_nobody_holds_here_ends_nothing(members):
    assert spawn_remote.handle({"kind": "agent-stop", "address": "box-1/claude:nobody"}, "mac/user")["stopped"] == []


def test_stop_by_address_never_reaches_a_session_spawn_did_not_record(members):
    spawn_remote.handle({"kind": "agent-stop", "address": "box-1/claude:users-own-session"}, "mac/user")
    assert members.killed == []


def test_stop_address_says_whether_the_machine_stopped_an_agent(mac):
    mac.answers[("box-3", "agent-stop")] = {"stopped": [{"tmux": "x", "was_running": True}]}
    assert spawn_remote.stop_address("box-3/claude:9f2c") is True


def test_stop_address_asks_the_machine_in_the_address(mac):
    spawn_remote.stop_address("box-3/claude:9f2c")
    assert mac.asked == [("box-3", "agent-stop", {"address": "box-3/claude:9f2c"})]


def test_survey_says_why_a_member_elsewhere_cannot_take_a_turn(pointers):
    pointers.answers[("box-1", "agents")] = {"node": "box-1", "rows": [_there("swarm-ab12cd-2-claude", trouble="no login")]}
    assert spawn_remote.survey("ab12cd")[1]["box-1:swarm-ab12cd-2-claude"].trouble == "no login"


# --- a machine that restarted between its check and the start ---

CODEX_SIGN_IN = """  Welcome to Codex, OpenAI's command-line coding agent

> 1. Sign in with ChatGPT
     Usage included with Plus, Pro, Business, and Enterprise plans

  2. Sign in with Device Code

  Press enter to continue"""


def test_a_start_is_refused_when_the_machine_lost_a_variable_it_needs(monkeypatch, box):
    monkeypatch.setattr(spawn_remote, "server_variables", lambda: {"OTHER"})
    with pytest.raises(remote.Refused, match="box-1 lost the variables A_TOKEN, B_TOKEN: its tmux server restarted"):
        _start(box, needs=["B_TOKEN", "A_TOKEN", "OTHER"])


def test_a_start_refused_for_lost_variables_starts_no_session(monkeypatch, box):
    monkeypatch.setattr(spawn_remote, "server_variables", set)
    with pytest.raises(remote.Refused):
        _start(box, needs=["A_TOKEN"])
    assert box.started == []


def test_a_start_goes_ahead_on_a_machine_that_has_the_variables_it_needs(monkeypatch, box):
    monkeypatch.setattr(spawn_remote, "server_variables", lambda: {"A_TOKEN"})
    _registers(monkeypatch, box)
    assert _start(box, needs=["A_TOKEN"])["state"] == "registered"


def test_a_start_that_needs_no_variable_does_not_ask_tmux_for_them(monkeypatch, box):
    monkeypatch.setattr(spawn_remote, "server_variables", lambda: pytest.fail("asked"))
    _registers(monkeypatch, box)
    assert _start(box)["state"] == "registered"


@pytest.mark.parametrize("needs", ["A_TOKEN", ["two words"], ["A=b"], [7], [f"N{n}" for n in range(17)]],
                         ids=["not-a-list", "a-space", "a-value", "not-text", "too-many"])
def test_a_start_takes_only_variable_names_as_needs(box, needs):
    with pytest.raises(ValueError, match="needs as a list of variable names"):
        _start(box, needs=needs)


def test_the_variables_of_tmux_are_listed_without_their_values(monkeypatch):
    asked = []
    monkeypatch.setattr(spawn_remote.subprocess, "run", lambda command, **kw: asked.append(command) or subprocess.CompletedProcess(
        command, 0, "A_TOKEN\n", ""))
    spawn_remote.server_variables()
    assert asked == ["tmux show-environment -g 2>/dev/null | cut -d= -f1"]


def test_a_variable_tmux_was_told_to_remove_is_not_one_it_gives(monkeypatch):
    monkeypatch.setattr(spawn_remote.subprocess, "run", lambda command, **kw: subprocess.CompletedProcess(
        command, 0, "A_TOKEN\n-B_TOKEN\n", ""))
    assert spawn_remote.server_variables() == {"A_TOKEN", "-B_TOKEN"}


def _asks_for_its_login(monkeypatch, box):
    monkeypatch.setattr(router.ADAPTERS["codex"], "list_sessions", lambda: [])
    monkeypatch.setattr(spawn, "start", lambda name, cwd, command: box.screens.__setitem__(name, CODEX_SIGN_IN))


def test_an_agent_that_asks_for_its_login_before_it_registers_is_refused(monkeypatch, box):
    _asks_for_its_login(monkeypatch, box)
    with pytest.raises(remote.Refused, match=r"codex has no login on box-1: log it in with `codex login --device-auth`\. The "
                                             r"agent was stopped\."):
        _start(box, harness="codex")


def test_an_agent_that_asks_for_its_login_before_it_registers_is_not_left_running(monkeypatch, box):
    _asks_for_its_login(monkeypatch, box)
    with pytest.raises(remote.Refused):
        _start(box, harness="codex", tmux="codex-w-1a2b")
    assert (box.killed, spawn.load_registry()) == (["codex-w-1a2b"], {})


@pytest.fixture
def given(mac, registered_box, monkeypatch):
    """box-1 is this machine's box: `pushed` counts how often it was given its variables again, `replies` its answers."""
    from one_conv.live import box
    mac.pushed, mac.replies = [], []
    monkeypatch.setattr(box, "ensure_env", lambda item: mac.pushed.append(1) or True)

    def answer(fields):
        reply = mac.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply
    mac.answers[("box-1", "agent-start")] = answer
    return mac


LOST = "box-1 lost the variables CLAUDE_CODE_OAUTH_TOKEN: its tmux server restarted since it was given them. `one-conv live box check box-1 --repair` gives them again."
NO_LOGIN = "claude has no login on box-1: log it in with `claude auth login`. The agent was stopped."


def test_start_names_the_variables_this_machine_gave_the_box(mac, registered_box):
    mac.answers[("box-1", "agent-start")] = REGISTERED
    _ask_start()
    assert mac.asked[0][2]["needs"] == ["CLAUDE_CODE_OAUTH_TOKEN"]


def test_start_names_no_variable_for_a_machine_it_did_not_register(mac):
    mac.answers[("box-1", "agent-start")] = REGISTERED
    _ask_start()
    assert mac.asked[0][2]["needs"] == []


@pytest.mark.parametrize("refusal", [LOST, NO_LOGIN], ids=["variables-lost", "no-login"])
def test_a_box_that_lost_its_variables_is_given_them_and_asked_once_more(given, refusal):
    given.replies += [remote.Refused(refusal), REGISTERED]
    assert _ask_start().address == "box-1/claude:new"


def test_a_box_that_lost_its_variables_is_given_them_once(given):
    given.replies += [remote.Refused(LOST), REGISTERED]
    _ask_start()
    assert given.pushed == [1]


def test_a_box_refused_twice_for_its_login_says_what_to_renew(given):
    given.replies += [remote.Refused(NO_LOGIN), remote.Refused(NO_LOGIN)]
    with pytest.raises(remote.Refused, match="box-1 gets CLAUDE_CODE_OAUTH_TOKEN from op://Vault/boxes/claude"):
        _ask_start()


def test_a_box_is_asked_twice_at_most(given):
    given.replies += [remote.Refused(NO_LOGIN), remote.Refused(NO_LOGIN), REGISTERED]
    with pytest.raises(remote.Refused):
        _ask_start()
    assert given.replies == [REGISTERED]


def test_a_box_that_loses_its_variables_again_says_so_as_it_is(given):
    given.replies += [remote.Refused(LOST), remote.Refused(LOST)]
    with pytest.raises(remote.Refused, match=r"gives them again\.$"):
        _ask_start()


def test_a_box_that_has_all_its_variables_is_not_asked_again(mac, registered_box):
    mac.answers[("box-1", "agent-start")] = remote.Refused(NO_LOGIN)
    with pytest.raises(remote.Refused):
        _ask_start()
    assert len(mac.asked) == 1


def test_a_value_that_cannot_be_read_is_named_with_the_refusal(given, monkeypatch):
    from one_conv.live import box
    monkeypatch.setattr(box, "ensure_env", lambda item: (_ for _ in ()).throw(box.BoxError(
        "CLAUDE_CODE_OAUTH_TOKEN for box-1: 1Password is locked")))
    given.replies += [remote.Refused(LOST)]
    with pytest.raises(remote.Refused, match="They could not be given again: CLAUDE_CODE_OAUTH_TOKEN for box-1: 1Password is locked"):
        _ask_start()


def test_a_box_of_another_machine_is_given_its_variables_by_that_machine(mac, monkeypatch):
    monkeypatch.setattr(remote, "broker", lambda node="": "keeper")
    replies = [remote.Refused(NO_LOGIN), REGISTERED]
    mac.answers[("box-1", "agent-start")] = lambda fields: replies.pop(0) if len(replies) == 1 else (_ for _ in ()).throw(replies.pop(0))
    _ask_start()
    assert [(node, kind) for node, kind, _ in mac.asked] == [("box-1", "agent-start"), ("keeper", "box-start"),
                                                             ("box-1", "agent-start")]


def test_a_box_nobody_manages_is_not_asked_again(mac, monkeypatch):
    monkeypatch.setattr(remote, "broker", lambda node="": (_ for _ in ()).throw(remote.Refused("no online broker managing box-1")))
    mac.answers[("box-1", "agent-start")] = remote.Refused(NO_LOGIN)
    with pytest.raises(remote.Refused):
        _ask_start()
    assert len(mac.asked) == 1


@pytest.fixture
def kept_elsewhere(mac, monkeypatch):
    """box-1 was registered by node `keeper`, which names the variable it gave it."""
    from one_conv.live import box_create
    monkeypatch.setattr(spawn_remote, "_given", {})
    monkeypatch.setattr(box_create, "ready", lambda node, *a: ["CODEX_ACCESS_TOKEN"])
    monkeypatch.setattr(remote, "send_checkout", lambda node, cwd: "/srv/code/w")
    monkeypatch.setattr(remote, "broker", lambda node="": "keeper")
    mac.answers[("keeper", "box-start")] = {"node": "box-1", "env": ["CODEX_ACCESS_TOKEN", "GH_TOKEN"]}
    return mac


def test_a_start_on_a_box_of_another_machine_names_the_variables_its_keeper_gave_it(kept_elsewhere):
    kept_elsewhere.answers[("box-1", "agent-start")] = REGISTERED
    spawn_remote.prepare(["box-1"], "/w", False, {}, lambda line: None)
    _ask_start()
    assert kept_elsewhere.asked[0][2]["needs"] == ["CODEX_ACCESS_TOKEN"]


def test_a_box_given_its_variables_again_by_its_keeper_is_asked_with_the_names_the_keeper_says(kept_elsewhere):
    replies = [remote.Refused(NO_LOGIN), REGISTERED]
    kept_elsewhere.answers[("box-1", "agent-start")] = lambda fields: replies.pop(0) if len(replies) == 1 else (
        _ for _ in ()).throw(replies.pop(0))
    _ask_start()
    assert kept_elsewhere.asked[-1][2]["needs"] == ["CODEX_ACCESS_TOKEN", "GH_TOKEN"]


def test_names_a_keeper_sends_that_are_no_variable_names_are_left_out(kept_elsewhere, monkeypatch):
    monkeypatch.setattr(spawn_remote, "_given", {"box-1": ["GOOD_ONE", "two words", 7, "A=b"]})
    assert spawn_remote.needed("box-1") == ["GOOD_ONE"]


def test_no_more_names_are_sent_than_a_machine_takes(kept_elsewhere, monkeypatch):
    monkeypatch.setattr(spawn_remote, "_given", {"box-1": [f"N{n}" for n in range(40)]})
    assert len(spawn_remote.needed("box-1")) == spawn_remote.MAX_NEEDS


def test_a_login_variable_is_never_the_name_left_out(kept_elsewhere, monkeypatch):
    monkeypatch.setattr(spawn_remote, "_given", {"box-1": [f"A{n}" for n in range(16)] + ["CODEX_ACCESS_TOKEN"]})
    assert "CODEX_ACCESS_TOKEN" in spawn_remote.needed("box-1")
