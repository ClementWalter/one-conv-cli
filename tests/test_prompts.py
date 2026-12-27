# /// script
# requires-python = ">=3.12"
# ///
"""Questions nobody will answer: refused within seconds, on the machine they appear on, and the agent sent on."""

import pytest

from one_conv.live import prompts, router, spawn, spawn_remote, swarm_watch

QUESTION = "Run this command?\n> 1. Yes, run command\n  4. No, cancel\n  ↑/↓ Navigate · tab Amend\nesc to cancel      auto · Gemini Neon"
AGY_AT_WORK = "⡿ Running command... 5s\n────\n> Auto mode: edits & safe commands auto-approved\n────\nesc to cancel          auto · Gemini Neon · high"


class Desk:
    """This machine's agents: what each screen shows, the keys pressed, the messages sent."""

    def __init__(self):
        self.screens, self.pressed, self.sent, self.attached, self.spent = {}, [], [], set(), {}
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
    desk.add("m1")
    desk.glance(5)
    assert desk.pressed == [("m1", "Escape")]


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


@pytest.mark.parametrize("sessions, left_to_the_watcher", [({"watch-ab12cd"}, True), (set(), False)])
def test_the_bridge_leaves_a_swarm_to_the_watcher_beside_it(monkeypatch, sessions, left_to_the_watcher):
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: name in sessions)
    assert prompts.watched_here(spawn.Spawned("m1", "agy", "/w", swarm="ab12cd")) is left_to_the_watcher


def test_the_bridge_refuses_for_a_watcher_elsewhere(desk, monkeypatch):
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: False)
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
