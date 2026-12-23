#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "pytest==9.1.1",
#     "pytest-xdist==3.8.0",
#     "click==8.3.3",
#     "curl_cffi==0.13.0",
#     "pycryptodome==3.23.0",
#     "mcp==2.2.0",
#     "websockets==17.2",
#     "starlette==1.8.0",
#     "uvicorn==0.54.0",
#     "sqlalchemy==2.1.4",
#     "pydantic==2.12.5",
#     "httpx==0.28.1",
#     "numpy==2.5.4",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""Pausing and resuming a swarm: its agents, their commands, their messages, on every machine."""

import os
import shutil
import signal
import subprocess
import sys
import time
import uuid

import pytest
from click.testing import CliRunner

from one_conv.live import claude, held, remote, router, slots, spawn, spawn_remote, swarm_control
from one_conv.live.cli import build_live_group
from one_conv.live.model import LiveSession

SWARM, SUB = "ab12cd", "ef34ab"


@pytest.fixture
def world(monkeypatch):
    """This machine as node `mac` with a lead at work and an idle member; `asked` holds what other machines were asked."""
    monkeypatch.setattr(router, "node_name", lambda: "mac")
    monkeypatch.setattr(swarm_control, "SETTLE_SECONDS", 0)

    class World:
        def __init__(self):
            self.status = {"claude:lead": "busy", "claude:m2": "idle"}
            self.pressed, self.signals, self.delivered, self.asked, self.answers = [], [], [], [], {}
            self.stubborn = False
            # Each agent has a helper on its terminal and a command without one.
            self.below = {name: [spawn.Process(pid, True, False), spawn.Process(pid + 1, False, False)]
                          for name, pid in (("lead", 10), ("m2", 20), ("sub1", 30))}

        def press(self, name, key):
            self.pressed.append((name, key))
            if not self.stubborn:
                self.status[f"claude:{name}"] = "idle"

        def call(self, node, kind, timeout, **fields):
            self.asked.append((node, kind, fields))
            answer = self.answers.get(node, {})
            if isinstance(answer, Exception):
                raise answer
            return answer
    result = World()
    for name in ("lead", "m2"):
        spawn.record(spawn.Spawned(name, "claude", "/w", f"claude:{name}", "mac/claude:boss", 5.0, swarm=SWARM))
    monkeypatch.setattr(router, "ADAPTERS", {"claude": claude})
    monkeypatch.setattr(claude, "list_sessions", lambda: [
        LiveSession("claude", address.partition(":")[2], "/w", status=status) for address, status in result.status.items()])
    monkeypatch.setattr(claude, "deliver", lambda session, text: result.delivered.append((session.address, text)) or "delivered")
    monkeypatch.setattr(held, "bridge_running", lambda: True)
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: True)
    monkeypatch.setattr(spawn, "screen", lambda name, lines=15: "")
    monkeypatch.setattr(spawn, "press", result.press)
    monkeypatch.setattr(spawn, "below", lambda name: result.below[name])
    monkeypatch.setattr(spawn, "signal_all", lambda processes, number: result.signals.extend((row.pid, number) for row in processes))
    monkeypatch.setattr(remote, "call", result.call)
    return result


@pytest.fixture
def freezable(world):
    """The same agents, each with a process between it and tmux."""
    with spawn.changing() as registry:
        for current in registry.values():
            current.held = True
    return world


def pause(**options):
    return swarm_control.act(swarm_control.PAUSE, SWARM, **options)


def resume():
    return swarm_control.act(swarm_control.RESUME, SWARM)


def row(name):
    return spawn.load_registry()[name]


def run(*arguments):
    return CliRunner().invoke(build_live_group(["one-conv"]), list(arguments))


# --- one machine ---


def test_pause_interrupts_only_the_agents_at_work(world):
    pause()
    assert world.pressed == [("lead", "Escape")]


def test_pause_presses_escape_a_few_times_at_most(world):
    world.stubborn = True
    pause()
    assert world.pressed == [("lead", "Escape")] * swarm_control.PRESSES


def test_pause_freezes_only_the_commands_of_agents_tmux_would_wake(world):
    pause()
    assert sorted(world.signals) == [(11, signal.SIGSTOP), (21, signal.SIGSTOP)]


def test_pause_freezes_the_whole_of_an_agent_that_can_be(freezable):
    pause()
    assert sorted(freezable.signals) == [(pid, signal.SIGSTOP) for pid in (10, 11, 20, 21)]


def test_an_agent_that_can_be_frozen_is_not_interrupted(freezable):
    pause()
    assert freezable.pressed == []


@pytest.fixture
def codex(freezable, monkeypatch):
    """The lead is a Codex whose turn shows on its screen until Escape ends it."""
    with spawn.changing() as registry:
        registry["lead"].harness = "codex"
    monkeypatch.setattr(spawn, "screen", lambda name, lines=15: "" if freezable.pressed or name != "lead" else
                        "• Working (49s • esc to interrupt)")
    return freezable


def test_codex_is_interrupted_since_its_turn_may_run_elsewhere(codex):
    pause()
    assert codex.pressed == [("lead", "Escape")]


def test_no_key_is_sent_to_an_agent_that_is_frozen_already(codex):
    codex.below["lead"] = [spawn.Process(10, True, True)]
    pause()
    assert codex.pressed == []


def test_an_agent_frozen_at_work_is_told_that_time_went_by(freezable):
    pause()
    resume()
    assert [(to, "were frozen meanwhile" in text) for to, text in freezable.delivered] == [("claude:lead", True)]


def test_a_paused_agent_is_listed_as_paused(world):
    pause()
    assert {session.status for session in router.list_all()} == {"paused"}


def test_a_message_to_a_paused_agent_is_held(world):
    pause()
    assert router.send("claude:m2", "news", None)["status"] == "held until claude:m2 is resumed"


def test_a_held_message_stays_while_the_agent_is_paused(world):
    pause()
    router.send("claude:m2", "news", None)
    assert held.deliver_due(router.list_all, router.ADAPTERS) == []


def test_a_held_message_arrives_once_the_agent_is_resumed(world):
    pause()
    router.send("claude:m2", "news", None)
    resume()
    held.deliver_due(router.list_all, router.ADAPTERS)
    assert ["news" in text for to, text in world.delivered if to == "claude:m2"] == [True]


def test_a_message_to_a_paused_agent_is_refused_without_a_bridge_to_deliver_it(world, monkeypatch):
    pause()
    monkeypatch.setattr(held, "bridge_running", lambda: False)
    with pytest.raises(router.LiveError, match="claude:m2 is paused"):
        router.send("claude:m2", "news", None)


def test_resume_lets_the_commands_go_on(world):
    pause()
    world.signals.clear()
    resume()
    assert sorted(world.signals) == [(11, signal.SIGCONT), (21, signal.SIGCONT)]


def test_resume_tells_only_the_interrupted_agent_to_carry_on(world):
    pause()
    resume()
    assert [to for to, _ in world.delivered] == ["claude:lead"]


def test_a_second_pause_keeps_who_was_interrupted(world):
    pause()
    pause()
    assert row("lead").interrupted


def test_resume_of_a_running_swarm_tells_nobody(world):
    resume()
    assert world.delivered == []


def test_keeping_a_swarm_paused_interrupts_an_agent_that_woke_up(world):
    pause()
    world.status["claude:m2"] = "busy"
    pause(again=True)
    assert world.pressed[-1] == ("m2", "Escape")


def test_keeping_a_swarm_paused_leaves_a_resumed_one_alone(world):
    pause()
    resume()
    world.status["claude:lead"] = "busy"
    world.pressed.clear()
    pause(again=True)
    assert (world.pressed, row("lead").paused) == ([], 0.0)


def test_nobody_is_hired_into_a_paused_swarm(world):
    pause()
    with pytest.raises(RuntimeError, match=f"swarm {SWARM} is paused"):
        spawn.start_agent("claude", spawn.Launch(["claude"], {}), "/w", "hired", 0, swarm_id=SWARM)


def test_pause_reaches_the_swarms_its_members_started(world):
    spawn.record(spawn.Spawned("sub1", "claude", "/w", "claude:sub1", "claude:m2", 6.0, swarm=SUB))
    pause()
    assert row("sub1").paused > 0


def test_pause_leaves_other_swarms_alone(world):
    spawn.record(spawn.Spawned("other", "claude", "/w", "claude:other", "claude:boss", 6.0, swarm=SUB))
    pause()
    assert row("other").paused == 0


# --- several machines ---


@pytest.fixture
def spread(world):
    """The swarm with one more member on box-1."""
    spawn.record(spawn.Spawned("box-1:m3", "claude", "/w", "box-1/claude:m3", "mac/claude:boss", 5.0, swarm=SWARM))
    return world


def test_pause_asks_the_machine_of_a_member_elsewhere(spread):
    pause()
    assert spread.asked == [("box-1", "agent-pause", {"swarm": SWARM})]


def test_a_member_elsewhere_is_recorded_as_paused(spread):
    pause()
    assert row("box-1:m3").paused > 0


def test_pause_follows_the_machines_and_swarms_another_one_names(spread):
    spread.answers["box-1"] = {"stopped": [], "swarms": [SWARM, SUB], "elsewhere": ["box-2"]}
    pause()
    assert sorted((node, fields["swarm"]) for node, _, fields in spread.asked) == [
        ("box-1", SWARM), ("box-2", SWARM), ("box-2", SUB)]


def test_a_machine_that_does_not_answer_is_named(spread):
    spread.answers["box-1"] = remote.Unreachable("box-1 did not answer within 20s")
    assert pause().failed == {("box-1", SWARM): "box-1 did not answer within 20s"}


@pytest.fixture
def stranger(world, monkeypatch):
    """A machine that knows nothing of the swarm, with box-1 and box-2 online."""
    with spawn.changing() as registry:
        registry.clear()
    monkeypatch.setattr(swarm_control.hubclient, "configured", lambda: object())
    monkeypatch.setattr(swarm_control.nodes, "listed", lambda hub: [
        {"node": "box-1", "online": True}, {"node": "box-2", "online": True}, {"node": "off", "online": False}, {"node": "mac", "online": True}])
    return world


def test_a_swarm_this_machine_does_not_know_is_looked_for_on_every_machine_online(stranger):
    pause()
    assert sorted(node for node, _, _ in stranger.asked) == ["box-1", "box-2"]


def test_a_machine_asked_on_a_guess_is_not_reported(stranger):
    stranger.answers["box-2"] = remote.Refused("box-2 does not accept this request")
    assert pause().failed == {}


def test_a_machine_asked_on_a_guess_is_reported_once_another_says_it_has_members(stranger):
    stranger.answers |= {"box-1": {"stopped": [{"tmux": "m3", "was_running": True}], "swarms": [SWARM], "elsewhere": ["box-2"]},
                         "box-2": remote.Refused("box-2 does not accept this request")}
    assert pause().failed == {("box-2", SWARM): "box-2 does not accept this request"}


def test_a_bridge_answers_a_pause_with_its_members(world):
    answer = spawn_remote.handle({"kind": "agent-pause", "swarm": SWARM}, "box-1/claude:x")
    assert [item["address"] for item in answer["stopped"]] == ["mac/claude:lead", "mac/claude:m2"]


def test_a_paused_swarm_keeps_its_machine_on(world):
    pause()
    assert spawn_remote.active_ago() < 5


# --- the commands ---


def test_pause_without_yes_only_lists(world):
    run("pause", SWARM)
    assert row("lead").paused == 0


def test_pause_says_who_is_paused(world):
    assert "paused mac/claude:lead (tmux session lead)" in run("pause", SWARM, "--yes").output


def test_resume_says_who_is_resumed(world):
    pause()
    assert "resumed mac/claude:lead (tmux session lead)" in run("resume", SWARM, "--yes").output


def test_a_member_cannot_pause_its_own_swarm(world, monkeypatch):
    monkeypatch.setattr(router, "whoami", lambda: LiveSession("claude", "m2"))
    assert "You are a member of that swarm" in run("pause", SWARM, "--yes").output


# --- real processes ---


@pytest.fixture
def pane():
    """A real tmux session, started as agents are, whose process runs a command without a terminal and one that shares its own."""
    if not shutil.which("tmux"):
        pytest.skip("needs tmux")
    name = f"one-conv-test-{uuid.uuid4().hex[:8]}"
    program = ("import subprocess, time; subprocess.Popen(['sleep', '301'], start_new_session=True); "
               "subprocess.Popen(['sleep', '302']); time.sleep(300)")
    spawn.start(name, os.getcwd(), spawn.Launch([sys.executable, "-c", program], {}))
    deadline = time.monotonic() + 20
    # The agent and its two commands.
    while len(spawn.below(name)) < 3 and time.monotonic() < deadline:
        time.sleep(0.05)
    processes = spawn.below(name)
    yield name
    subprocess.run(["tmux", "kill-session", "-t", f"={name}"], capture_output=True, check=False)
    spawn.signal_all(processes, signal.SIGKILL)


def test_a_command_is_told_from_the_agents_own_processes(pane):
    assert [process.has_terminal for process in spawn.below(pane)].count(False) == 1


def test_an_agent_stays_frozen_in_its_pane(pane):
    spawn.signal_all(spawn.below(pane), signal.SIGSTOP)
    # Longer than tmux takes to wake a child of its own.
    time.sleep(1)
    assert [process.is_frozen for process in spawn.below(pane)] == [True] * 3


def test_a_frozen_agent_goes_on(pane):
    spawn.signal_all(spawn.below(pane), signal.SIGSTOP)
    spawn.signal_all(spawn.below(pane), signal.SIGCONT)
    time.sleep(0.2)
    assert [process.is_frozen for process in spawn.below(pane)] == [False] * 3


def test_stop_ends_a_frozen_agent(pane):
    agent = spawn.below(pane)[0].pid
    spawn.record(spawn.Spawned(pane, "claude", "/w", "", started=5.0, paused=6.0, held=True))
    spawn.signal_all(spawn.below(pane), signal.SIGSTOP)
    spawn.stop(spawn.load_registry()[pane])
    time.sleep(0.5)
    assert subprocess.run(["ps", "-p", str(agent)], capture_output=True, check=False).returncode == 1


def test_the_queue_passes_over_a_frozen_command(pane, tmp_path):
    processes = spawn.below(pane)
    spawn.signal_all(processes[:1], signal.SIGSTOP)
    paths = [tmp_path / f"{index:020d}-{process.pid}.ticket" for index, process in enumerate(processes)]
    assert slots.frozen(paths) == {paths[0]}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, *sys.argv[1:]]))
