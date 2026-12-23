"""The swarm watcher: refusing prompts, replacing lost members and leads, waking a quiet lead."""

import shutil
import subprocess
import time
import uuid

import pytest
from click.testing import CliRunner

from one_conv.live import router, spawn, spawn_remote, swarm, swarm_watch
from one_conv.live.cli import build_live_group
from one_conv.live.model import LiveSession

# Footer of Claude Code's model-switch question.
PROMPT = "Ask · Model switch\n❯ 1. Switch automatically\n  2. Stay\n↑/↓ to navigate · enter to select · esc to cancel"
WORKING = "✢ Forming… (36s)\n❯ \n⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt"
IDLE = "✻ Baked for 19s\n❯ \n⏵⏵ auto mode on (shift+tab to cycle)"


class StubTerminal:
    """Members by tmux name: `screens` of those that run, `cut` for those whose machine does not answer."""

    def __init__(self):
        self.screens, self.pressed, self.attachments, self.cut, self.active = {}, [], set(), set(), []

    def survey(self, swarm_id, active):
        self.active.append(active)
        rows = swarm.members_of(swarm_id, spawn.load_registry())
        return rows, {row.tmux: None if row.tmux in self.cut else spawn_remote.Look(
            row.tmux in self.screens, row.tmux in self.attachments, self.screens.get(row.tmux, "")) for row in rows}

    def refuse(self, row):
        self.pressed.append(row.tmux)
        return row.tmux not in self.cut


@pytest.fixture
def team(monkeypatch):
    """A lead and two members on idle screens, with the messages the watcher sends; `check(n)` looks n times."""
    monkeypatch.setattr(router, "list_all", lambda *a: [])
    for name, lead in (("lead", True), ("m2", False), ("m3", False)):
        spawn.record(spawn.Spawned(name, "claude", "/w", f"claude:{name}", "claude:boss", swarm="ab12cd", lead=lead))

    class Team:
        def __init__(self):
            self.terminal, self.sent = StubTerminal(), []

        def check(self, times=1):
            return [self.watch.check() for _ in range(times)][-1]

        def told(self, address):
            return [text for to, text in self.sent if to == address]
    result = Team()
    result.terminal.screens = {"lead": IDLE, "m2": IDLE, "m3": IDLE}
    result.watch = swarm_watch.Watch("ab12cd", terminal=result.terminal, send=lambda *m: result.sent.append(m))
    return result


@pytest.mark.parametrize("screen, waits", [
    (PROMPT, True),
    ("Do you want to proceed?\n❯ 1. Yes\n  2. No\n\nEsc to cancel · Tab to amend", True),
    ("Run this command?\n  Skip (esc or n)", True),
    (WORKING, False),
    (IDLE, False),
    ("say esc to cancel\n" + "\n".join("abcdefg"), False),
])
def test_waits_on_prompt(screen, waits):
    assert swarm_watch.waits_on_prompt(screen) is waits


def test_a_fresh_prompt_is_left_alone(team):
    team.terminal.screens["m2"] = PROMPT
    team.check(2)
    assert team.terminal.pressed == []


def test_an_unanswered_prompt_is_refused_once(team):
    team.terminal.screens["m2"] = PROMPT
    team.check(6)
    assert team.terminal.pressed == ["m2"]


def test_the_lead_hears_of_a_refused_prompt(team):
    team.terminal.screens["m2"] = PROMPT
    team.check(3)
    assert "claude:m2 sat on a prompt" in team.told("claude:lead")[0]


def test_an_attached_terminal_gets_longer_to_answer(team):
    team.terminal.screens["m2"] = PROMPT
    team.terminal.attachments = {"m2"}
    team.check(swarm_watch.ATTACHED_PROMPT_CHECKS)
    assert team.terminal.pressed == []


def test_ask_mode_leaves_prompts_to_the_person(team):
    team.watch.refuse_prompts = False
    team.terminal.screens["m2"] = PROMPT
    team.check(6)
    assert team.terminal.pressed == []


def test_an_ended_member_is_reported_once(team):
    del team.terminal.screens["m2"]
    team.check(5)
    assert len([text for text in team.told("claude:lead") if "claude:m2 is lost" in text]) == 1


def test_a_member_that_ignores_escape_is_lost(team):
    team.terminal.screens["m2"] = PROMPT
    team.check(4)
    assert "claude:m2 is lost" in team.told("claude:lead")[-1]


def test_an_ended_lead_is_replaced(team):
    del team.terminal.screens["lead"]
    team.check()
    assert swarm.lead_of(swarm.members_of("ab12cd", spawn.load_registry())).tmux == "m2"


def test_the_whole_team_learns_the_new_lead(team):
    del team.terminal.screens["lead"]
    team.check()
    assert "claude:m2 leads from now on" in team.told("claude:m3")[0]


def test_a_quiet_lead_is_woken(team):
    team.check(swarm_watch.QUIET_CHECKS + 1)
    assert "Quiet as well: claude:m2, claude:m3" in team.told("claude:lead")[0]


def test_a_finished_team_is_woken_once(team):
    team.check(swarm_watch.QUIET_CHECKS + 1)
    team.terminal.screens["lead"] = IDLE + " done"
    team.check(3 * swarm_watch.QUIET_CHECKS)
    assert len(team.told("claude:lead")) == 1


def test_a_lead_deaf_to_the_wake_up_is_replaced(team):
    team.check(swarm_watch.QUIET_CHECKS + swarm_watch.DEAF_CHECKS + 1)
    assert "You lead from now on" in team.told("claude:m2")[0]


def test_member_trouble_never_reaches_the_initiator(team):
    team.terminal.screens = {"m3": PROMPT}
    team.check(3)
    assert team.told("claude:boss") == []


def test_the_initiator_hears_when_nobody_is_left(team):
    team.terminal.screens = {}
    team.check()
    assert "no working member left" in team.told("claude:boss")[0]


def test_the_watch_ends_when_nobody_is_left(team):
    team.terminal.screens = {}
    assert team.check() is False


def test_the_watch_ends_silently_once_the_swarm_is_stopped(team):
    spawn.save_registry({})
    assert (team.check(), team.sent) == (False, [])


def test_an_unreachable_lead_does_not_end_the_watch(team):
    def fail(*_):
        raise router.LiveError("gone")
    team.watch.send = fail
    del team.terminal.screens["m2"]
    assert team.check() is True


@pytest.fixture
def hire(monkeypatch, tmp_path):
    """Runs `live spawn` as member claude:m1 of swarm ab12cd; returns the hired agent's record."""
    spawn.record(spawn.Spawned("swarm-ab12cd-1-claude", "claude", "/w", "claude:m1", swarm="ab12cd"))
    started = []
    monkeypatch.setattr(router, "whoami", lambda *a, **kw: LiveSession("claude", "m1"))
    monkeypatch.setattr(spawn, "start", lambda name, cwd, command: started.append(name))
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: bool(started))
    monkeypatch.setattr(router.ADAPTERS["cursor"], "list_sessions",
                        lambda: [LiveSession("cursor", "k1", str(tmp_path))] if started else [])

    def run(*extra):
        CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "cursor", "--cwd", str(tmp_path), "--brief", "b",
                                                            "--session", "hired", "--yes", *extra])
        return spawn.load_registry()["hired"]
    return run


def test_a_hire_joins_the_swarm_of_its_hirer(hire):
    assert hire().swarm == "ab12cd"


def test_a_hire_can_name_its_swarm(hire):
    assert hire("--swarm", "ff00ff").swarm == "ff00ff"


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_escape_reaches_a_real_terminal(tmp_path):
    name, answer = f"oneconv-test-{uuid.uuid4().hex[:8]}", tmp_path / "key"
    script = "read -rsn1 key; printf %s \"$key\" | od -An -tx1 > " + str(answer)
    subprocess.run(["tmux", "new-session", "-d", "-s", name, "--", "bash", "-c", script], check=True)
    try:
        swarm_watch.Terminal().refuse(spawn.Spawned(name, "claude", "/w"))
        deadline = time.monotonic() + 10
        while not (answer.exists() and answer.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        subprocess.run(["tmux", "kill-session", "-t", f"={name}"], check=False, capture_output=True)
    assert answer.read_text().strip() == "1b"
