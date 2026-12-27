# /// script
# requires-python = ">=3.12"
# ///
"""Questions nobody will answer: refused within seconds, on the machine they appear on, and the agent sent on."""

import json
import shutil
import uuid

import pytest

from one_conv.live import charter, prompts, router, spawn, spawn_remote, swarm_watch

QUESTION = "Run this command?\n> 1. Yes, run command\n  4. No, cancel\n  ↑/↓ Navigate · tab Amend\nesc to cancel      auto · Gemini Neon"
AGY_AT_WORK = "⡿ Running command... 5s\n────\n> Auto mode: edits & safe commands auto-approved\n────\nesc to cancel          auto · Gemini Neon · high"


class Desk:
    """This machine's agents: what each screen shows, the keys pressed, the messages sent."""

    def __init__(self):
        self.screens, self.pressed, self.sent, self.attached, self.spent = {}, [], [], set(), {}
        self.noted = {}  # tmux session -> the mode noted on it
        self.refuser = prompts.Refuser(lambda *message: self.sent.append(message))

    def add(self, name: str, screen: str = QUESTION, **facts):
        spawn.record(spawn.Spawned(name, "agy", "/w", f"agy:{name}", **{"swarm": "ab12cd", "mode": "yolo", **facts}))
        self.screens[name] = screen

    def glance(self, times: int = 1) -> list[str]:
        return [self.refuser.glance(lambda row: True) for _ in range(times)][-1]


@pytest.fixture
def desk(monkeypatch):
    here = Desk()
    monkeypatch.setattr(spawn, "screen", lambda name, lines=15: here.screens[name])
    monkeypatch.setattr(spawn, "running", lambda: {name: here.noted.get(name, "") for name in here.screens})
    monkeypatch.setattr(spawn, "press", lambda name, key: here.pressed.append((name, key)))
    monkeypatch.setattr(spawn, "attached", lambda name: name in here.attached)
    monkeypatch.setattr(spawn_remote, "look", lambda name, *a: spawn_remote.Look(True, spent=here.spent.get(name)))
    return here


def test_a_question_is_refused_at_the_second_glance(desk):
    desk.add("m1")
    desk.glance(2)
    assert desk.pressed == [("m1", "Escape")]


def test_a_question_seen_once_is_left_alone(desk):
    desk.add("m1")
    desk.glance()
    assert desk.pressed == []


def test_a_refused_question_gets_one_escape(desk):
    desk.add("m1", "Run this command?\n  Skip (esc or n)")
    desk.glance(5)
    assert desk.pressed == [("m1", "Escape")]


def test_a_question_that_escape_did_not_close_gets_its_own_no_once(desk):
    desk.add("m1")
    desk.glance(6)
    assert desk.pressed == [("m1", "Escape"), ("m1", "4")]


def test_an_agent_is_told_once_about_a_question_refused_twice(desk):
    desk.add("m1")
    desk.glance(6)
    assert len(desk.sent) == 1


FILE_QUESTION = ("Reason: outside workspace\nAccept this file edit?\n> 1. Yes, accept this change\n"
                 "  2. Yes, and always allow non-workspace access\n  3. No, reject this change\n  ↑/↓ Navigate · f full diff\n"
                 "esc to cancel           auto · Gemini Neon · high · ⚑ 1 needs you · alt+[ agents")


def test_agys_file_question_ignores_escape_and_gets_its_no(desk):
    desk.add("m1", FILE_QUESTION)
    desk.glance(2)
    assert desk.pressed == [("m1", "3")]


@pytest.mark.parametrize("text, key", [
    (QUESTION, "Escape"),
    (FILE_QUESTION, "3"),
    ("Do you want to proceed?\n❯ 1. Yes\n  2. No\n\nEsc to cancel", "Escape"),
    ("Accept this file edit?\n> 1. Yes, accept this change", "Escape"),
])
def test_the_key_that_refuses(text, key):
    assert spawn.refusal(text) == key


def test_the_same_question_asked_again_later_is_refused_again(desk):
    desk.add("m1")
    desk.glance(2)
    desk.screens["m1"] = AGY_AT_WORK
    desk.glance()
    desk.screens["m1"] = QUESTION
    desk.glance(2)
    assert len(desk.pressed) == 2


def test_the_agent_is_told_to_go_on(desk):
    desk.add("m1")
    desk.glance(2)
    assert desk.sent == [("agy:m1", prompts.GO_ON)]


def test_an_agent_that_cannot_be_told_ends_nothing(desk):
    def unreachable(*message):
        raise router.LiveError("gone")
    desk.add("m1")
    desk.refuser.tell = unreachable
    assert desk.glance(2) == ["m1"]


@pytest.mark.parametrize("facts", [{"mode": "ask"}, {"mode": ""}, {"paused": 5.0}])
def test_a_question_that_is_somebody_elses_stays_open(desk, facts):
    desk.add("m1", **facts)
    desk.glance(3)
    assert desk.pressed == []


def test_a_question_a_person_looks_at_stays_open(desk):
    desk.add("m1")
    desk.attached.add("m1")
    desk.glance(3)
    assert desk.pressed == []


def test_the_menu_of_an_empty_subscription_stays_open(desk):
    desk.add("m1")
    desk.spent["m1"] = 0.0
    desk.glance(3)
    assert desk.pressed == []


def test_an_agent_on_another_machine_is_left_to_that_machine(desk):
    desk.add("box-1:m1")
    desk.glance(3)
    assert desk.pressed == []


def test_agy_at_work_is_not_taken_for_a_question():
    assert spawn.waits_on_prompt(AGY_AT_WORK) is False


def test_agy_at_work_is_seen_working():
    assert spawn.turn_runs(AGY_AT_WORK) is True


def test_agys_question_is_seen():
    assert spawn.waits_on_prompt(QUESTION) is True


def test_agys_question_is_no_running_turn():
    assert spawn.turn_runs(QUESTION) is False


@pytest.mark.parametrize("sessions, left_to_the_watcher", [
    ({"watch-ab12cd": prompts.GLANCES}, True), ({"watch-ab12cd": ""}, False), ({}, False)])
def test_the_bridge_leaves_a_swarm_to_the_watcher_beside_it(monkeypatch, sessions, left_to_the_watcher):
    monkeypatch.setattr(spawn, "running", lambda: sessions)
    assert prompts.watched_here(spawn.Spawned("m1", "agy", "/w", swarm="ab12cd")) is left_to_the_watcher


def test_the_bridge_refuses_for_a_watcher_elsewhere(desk, monkeypatch):
    desk.add("m1")
    guard = prompts.Guard(seconds=0.01)
    guard.refuser = desk.refuser
    pressed = prompts.threading.Event()
    monkeypatch.setattr(spawn, "press", lambda name, key: pressed.set())
    guard.start()
    found = pressed.wait(5)
    guard.stop()
    assert found


def test_the_watcher_glances_between_its_checks(monkeypatch):
    glances, checks = [], iter([True, False])
    monkeypatch.setattr(swarm_watch.Watch, "check", lambda self: next(checks))

    class Counting:
        def glance(self, minded):
            glances.append(1)
    swarm_watch.run("ab12cd", "yolo", sleep=lambda seconds: None, refuser=Counting())
    assert len(glances) == 12


@pytest.mark.parametrize("mode", spawn.MODES)
def test_a_start_says_its_mode(mode):
    assert spawn.launch("claude", "b", "/w", [], mode).mode == mode


@pytest.fixture
def cut(desk):
    """An agent whose registry row an older version rewrote without its mode."""
    desk.add("m1", mode="")
    return desk


def test_the_mode_noted_on_the_session_counts_when_the_registry_lost_it(cut):
    cut.noted["m1"] = "yolo"
    cut.glance(2)
    assert cut.pressed == [("m1", "Escape")]


def test_the_mode_of_the_swarm_counts_when_nothing_else_says(cut):
    charter.save(charter.Charter("ab12cd", "ship it", mode="yolo"))
    cut.glance(2)
    assert cut.pressed == [("m1", "Escape")]


def test_an_agent_hired_to_ask_keeps_its_questions_in_a_yolo_swarm(cut):
    charter.save(charter.Charter("ab12cd", "ship it", mode="yolo"))
    cut.noted["m1"] = "ask"
    cut.glance(2)
    assert cut.pressed == []


def test_an_agent_that_no_longer_runs_is_not_looked_at(desk):
    desk.add("m1")
    del desk.screens["m1"]
    assert desk.glance(2) == []


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_a_session_carries_the_mode_its_agent_started_in(tmp_path):
    name = f"oc-test-mode-{uuid.uuid4().hex[:6]}"
    spawn.start(name, str(tmp_path), spawn.Launch(["sleep", "30"], {}, mode="yolo"))
    try:
        assert spawn.running()[name] == "yolo"
    finally:
        spawn._tmux("kill-session", "-t", f"={name}")


def test_what_a_newer_version_noted_about_an_agent_is_kept():
    spawn.record(spawn.Spawned("m1", "agy", "/w", started=5.0))
    rows = json.loads(spawn.registry_path().read_text())
    rows["m1"]["from_the_future"] = "kept"
    spawn.registry_path().write_text(json.dumps(rows))
    spawn.give_role("m1", "tester")
    assert json.loads(spawn.registry_path().read_text())["m1"]["from_the_future"] == "kept"


def test_an_unwatched_agy_may_write_in_a_folder_of_its_own(tmp_path):
    command = spawn.launch("agy", "brief", str(tmp_path), [], "yolo")
    assert command.argv[command.argv.index("--add-dir") + 1] == command.scratch


def test_agy_learns_where_its_own_folder_is(tmp_path):
    command = spawn.launch("agy", "brief", str(tmp_path), [], "yolo")
    assert f"go in {command.scratch}, which is yours" in command.argv[-1]


def test_an_agy_that_asks_its_person_gets_no_folder(tmp_path):
    assert spawn.launch("agy", "brief", str(tmp_path), [], "ask").scratch == ""
