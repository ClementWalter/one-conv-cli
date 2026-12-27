"""The swarm watcher: refusing prompts, replacing lost members and leads, waking a quiet lead."""

import shutil
import subprocess
import time
import uuid

import pytest
from click.testing import CliRunner

from one_conv import board
from one_conv.live import pulse, remote, router, spawn, spawn_remote, swarm, swarm_watch
from one_conv.live.cli import build_live_group
from one_conv.live.model import LiveSession

# Footer of Claude Code's model-switch question.
PROMPT = "Ask · Model switch\n❯ 1. Switch automatically\n  2. Stay\n↑/↓ to navigate · enter to select · esc to cancel"
WORKING = "✢ Forming… (36s)\n❯ \n⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt"
IDLE = "✻ Baked for 19s\n❯ \n⏵⏵ auto mode on (shift+tab to cycle)"


class StubTerminal:
    """Members by tmux name: `screens` of those that run, `cut` for those whose machine does not answer."""

    def __init__(self):
        self.screens, self.pressed, self.attachments, self.cut, self.active, self.troubles = {}, [], set(), set(), [], {}
        self.paused, self.board = False, []
        self.spent, self.subs, self.heirs, self.asked, self.reinstated = {}, [], [], [], []

    def subscriptions(self, node):
        return self.subs

    def relieve(self, row, facts, backups, mode, until, model_only):
        self.asked.append((row.tmux, facts, backups))
        if not self.heirs:
            raise remote.Refused("agy: not logged in")
        harness = self.heirs.pop(0)
        heir = spawn.Spawned(f"{row.tmux}-by-{harness}", harness, row.cwd, f"{harness}:{row.tmux}", row.by, 9.0, swarm=facts.swarm_id)
        spawn.record(heir)
        self.screens[heir.tmux] = IDLE
        with spawn.changing() as registry:
            registry[row.tmux].relieved_by = heir.address
        return heir

    def reinstate(self, row):
        self.reinstated.append(row.tmux)
        with spawn.changing() as registry:
            registry[row.tmux].relieved_by = ""
        return True

    def keep_paused(self, swarm_id):
        return self.paused

    def posts(self, swarm_id):
        if isinstance(self.board, Exception):
            raise self.board
        return self.board

    def survey(self, swarm_id, active):
        self.active.append(active)
        rows = swarm.members_of(swarm_id, spawn.load_registry())
        return rows, {row.tmux: None if row.tmux in self.cut else spawn_remote.Look(
            row.tmux in self.screens, row.tmux in self.attachments, self.screens.get(row.tmux, ""),
            prompt=spawn.waits_on_prompt(self.screens.get(row.tmux, "")), trouble=self.troubles.get(row.tmux, ""),
            spent=self.spent.get(row.tmux))
            for row in rows}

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


def test_a_lead_whose_own_prompt_was_refused_is_told_to_carry_on(team):
    team.terminal.screens["lead"] = PROMPT
    team.check(3)
    assert "You sat on a prompt" in team.told("claude:lead")[0]


def test_a_lead_whose_own_prompt_was_refused_is_not_told_to_fire_itself(team):
    team.terminal.screens["lead"] = PROMPT
    team.check(3)
    assert "fire it" not in team.told("claude:lead")[0]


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


# --- members on other machines ---


@pytest.fixture
def spread(monkeypatch):
    """A lead here and two members on box-1, all on idle screens; `cut()` stops box-1 answering, `back()` ends the cut."""
    monkeypatch.setattr(router, "list_all", lambda *a: [])
    monkeypatch.setattr(router, "node_name", lambda: "mac")
    for name, address, lead in (("lead", "claude:lead", True), ("box-1:m2", "box-1/claude:m2", False),
                                ("box-1:m3", "box-1/claude:m3", False)):
        spawn.record(spawn.Spawned(name, "claude", "/w", address, "mac/claude:boss", swarm="ab12cd", lead=lead))

    class Team:
        def __init__(self):
            self.terminal, self.sent = StubTerminal(), []

        def check(self, times=1):
            return [self.watch.check() for _ in range(times)][-1]

        def told(self, address):
            return [text for to, text in self.sent if to == address]

        def cut(self, *names):
            self.terminal.cut = set(names or ("box-1:m2", "box-1:m3"))

        def back(self):
            self.terminal.cut = set()
    result = Team()
    result.terminal.screens = {"lead": IDLE, "box-1:m2": IDLE, "box-1:m3": IDLE}
    result.watch = swarm_watch.Watch("ab12cd", terminal=result.terminal, send=lambda *m: result.sent.append(m))
    return result


def test_a_machine_that_does_not_answer_does_not_make_its_members_lost(spread):
    spread.cut()
    spread.check(swarm_watch.AWAY_CHECKS + 40)
    assert not any("is lost" in text for text in spread.told("claude:lead"))


def test_a_short_cut_is_not_reported(spread):
    spread.cut()
    spread.check(swarm_watch.AWAY_CHECKS - 1)
    assert spread.sent == []


def test_a_machine_that_does_not_answer_is_reported_to_the_lead_as_unreachable(spread):
    spread.cut()
    spread.check(swarm_watch.AWAY_CHECKS)
    assert "box-1/claude:m2: its machine box-1 has not answered for 5 minutes" in spread.told("claude:lead")[0]


def test_an_unreachable_machine_is_reported_once(spread):
    spread.cut()
    spread.check(swarm_watch.AWAY_CHECKS + 30)
    assert sum("has not answered" in text for text in spread.told("claude:lead")) == 1


def test_the_report_of_an_unreachable_machine_names_the_repair(spread):
    spread.cut()
    spread.check(swarm_watch.AWAY_CHECKS)
    assert "`one-conv live box check box-1 --repair`" in spread.told("claude:lead")[0]


def test_a_member_that_answers_again_is_reported_as_back(spread):
    spread.cut()
    spread.check(swarm_watch.AWAY_CHECKS)
    spread.back()
    spread.check()
    assert "- box-1/claude:m2 answers again: its machine box-1 is back." in spread.told("claude:lead")[1]


def test_a_member_whose_machine_says_it_ended_after_a_cut_is_lost(spread):
    spread.cut()
    spread.check(swarm_watch.AWAY_CHECKS)
    spread.back()
    del spread.terminal.screens["box-1:m2"]
    spread.check()
    assert "- box-1/claude:m2 is lost: it ended." in spread.told("claude:lead")[1]


def test_a_lost_member_elsewhere_is_cleared_by_the_address_every_machine_can_use(spread):
    del spread.terminal.screens["box-1:m2"]
    spread.check()
    assert "`one-conv live stop box-1/claude:m2 --yes`" in spread.told("claude:lead")[0]


def test_a_member_here_is_named_to_a_lead_elsewhere_with_this_machines_name(spread):
    swarm.make_lead("ab12cd", "box-1:m2")
    spawn.record(spawn.Spawned("m4", "claude", "/w", "claude:m4", swarm="ab12cd"))
    spread.check()
    assert "- mac/claude:m4 is lost: it ended." in spread.told("box-1/claude:m2")[0]


def test_a_prompt_on_another_machine_is_refused_there(spread):
    spread.terminal.screens["box-1:m2"] = PROMPT
    spread.check(4)
    assert spread.terminal.pressed == ["box-1:m2"]


def test_a_refusal_that_did_not_reach_the_machine_is_tried_again(spread):
    spread.terminal.screens["box-1:m2"] = PROMPT
    spread.terminal.refuse = lambda row: False
    spread.check(5)
    assert not any("is lost" in text for text in spread.told("claude:lead"))


def test_a_lead_whose_machine_is_cut_off_keeps_the_role_at_first(spread):
    swarm.make_lead("ab12cd", "box-1:m2")
    spread.cut("box-1:m2", "box-1:m3")
    spread.check(swarm_watch.AWAY_LEAD_CHECKS - 1)
    assert spawn.load_registry()["box-1:m2"].lead is True


def test_a_lead_whose_machine_stays_cut_off_hands_the_role_to_a_member_that_answers(spread):
    swarm.make_lead("ab12cd", "box-1:m2")
    spread.cut()
    spread.check(swarm_watch.AWAY_LEAD_CHECKS)
    assert spawn.load_registry()["lead"].lead is True


def test_the_new_lead_is_told_why_it_leads(spread):
    swarm.make_lead("ab12cd", "box-1:m2")
    spread.cut()
    spread.check(swarm_watch.AWAY_LEAD_CHECKS)
    assert "the lead box-1/claude:m2 has not answered for 20 minutes" in spread.told("claude:lead")[0]


def test_the_role_is_handed_over_late_when_nobody_answered_at_the_deadline(spread):
    swarm.make_lead("ab12cd", "box-1:m2")
    spread.cut("lead", "box-1:m2", "box-1:m3")
    spread.check(swarm_watch.AWAY_LEAD_CHECKS + 3)
    spread.cut("box-1:m2", "box-1:m3")
    spread.check()
    assert spawn.load_registry()["lead"].lead is True


def test_the_former_lead_is_told_who_leads_once_its_machine_is_back(spread):
    swarm.make_lead("ab12cd", "box-1:m2")
    spread.cut()
    spread.check(swarm_watch.AWAY_LEAD_CHECKS)
    spread.back()
    spread.check()
    assert "while your machine did not answer, mac/claude:lead became the lead" in spread.told("box-1/claude:m2")[0]


def test_the_former_lead_is_told_once(spread):
    swarm.make_lead("ab12cd", "box-1:m2")
    spread.cut()
    spread.check(swarm_watch.AWAY_LEAD_CHECKS)
    spread.back()
    spread.check(3)
    assert len(spread.told("box-1/claude:m2")) == 1


def test_a_member_cut_off_during_the_hand_over_hears_of_it_too(spread):
    swarm.make_lead("ab12cd", "box-1:m2")
    spread.cut()
    spread.check(swarm_watch.AWAY_LEAD_CHECKS)
    spread.back()
    spread.check()
    assert "mac/claude:lead became the lead" in spread.told("box-1/claude:m3")[0]


def test_a_lead_is_not_told_of_its_own_cut(spread):
    swarm.make_lead("ab12cd", "box-1:m2")
    spread.cut()
    spread.check(swarm_watch.AWAY_CHECKS + 2)
    assert spread.sent == []


def test_a_lead_back_from_a_cut_hears_what_happened_meanwhile(spread):
    swarm.make_lead("ab12cd", "box-1:m2")
    spread.cut("box-1:m2")
    del spread.terminal.screens["box-1:m3"]
    spread.check(3)
    spread.back()
    spread.check()
    assert "- box-1/claude:m3 is lost: it ended." in spread.told("box-1/claude:m2")[0]


def test_a_member_made_lead_after_a_long_quiet_time_gets_its_time_to_react(spread):
    swarm.make_lead("ab12cd", "box-1:m2")
    spread.cut()
    spread.check(swarm_watch.AWAY_LEAD_CHECKS + swarm_watch.DEAF_CHECKS - 1)
    assert spawn.load_registry()["lead"].lead is True


def test_a_cut_off_lead_is_not_woken(spread):
    swarm.make_lead("ab12cd", "box-1:m2")
    spread.check(swarm_watch.QUIET_CHECKS - 2)
    spread.cut()
    spread.check(4)
    assert spread.told("box-1/claude:m2") == []


def test_machines_are_told_the_swarm_works_while_members_move(spread):
    spread.check(3)
    assert spread.terminal.active == [True, True, True]


def test_machines_are_told_the_swarm_rests_once_nobody_moved_for_long(spread):
    spread.check(swarm_watch.ACTIVE_CHECKS + 2)
    assert spread.terminal.active[-1] is False


def test_a_member_that_moves_makes_the_swarm_work_again(spread):
    spread.check(swarm_watch.ACTIVE_CHECKS + 2)
    spread.terminal.screens["box-1:m3"] = WORKING
    spread.check(2)
    assert spread.terminal.active[-1] is True


def test_a_change_above_the_lines_a_machine_sends_counts_as_movement(spread, monkeypatch):
    marks = iter("abcdefghijklmnopqrstuvwxyz" * 4)
    survey = spread.terminal.survey

    def moving(swarm_id, active):
        rows, looks = survey(swarm_id, active)
        looks["box-1:m3"].mark = next(marks)
        return rows, looks
    spread.terminal.survey = moving
    spread.check(swarm_watch.ACTIVE_CHECKS + 2)
    assert spread.terminal.active[-1] is True


def test_a_message_to_a_member_here_is_signed_by_the_watcher(monkeypatch):
    sent = []
    monkeypatch.setattr(router, "node_name", lambda: "mac")
    monkeypatch.setattr(router, "send", lambda target, text, sender, origin, **kw: sent.append((target, origin)))
    swarm_watch._send("claude:lead", "wake up")
    assert sent == [("claude:lead", "swarm-watch")]


def test_a_message_to_another_machine_travels_as_the_sender_the_relay_accepts(monkeypatch):
    sent = []
    monkeypatch.setattr(router, "node_name", lambda: "mac")
    monkeypatch.setattr(router, "send", lambda target, text, sender, origin, **kw: sent.append((target, origin)))
    swarm_watch._send("box-1/claude:m2", "wake up")
    assert sent == [("box-1/claude:m2", "unknown")]


def test_a_message_to_another_machine_still_says_it_is_the_watchers(monkeypatch):
    sent = []
    monkeypatch.setattr(router, "node_name", lambda: "mac")
    monkeypatch.setattr(router, "send", lambda target, text, *a, **kw: sent.append(text))
    swarm_watch._send("box-1/claude:m2", "wake up")
    assert sent == ["From swarm-watch, this swarm's watcher:\nwake up"]


def test_nobody_is_made_lead_while_no_machine_answers(spread):
    spread.cut()
    del spread.terminal.screens["lead"]
    spread.check(3)
    assert spread.sent == []


def test_the_first_member_whose_machine_answers_leads_after_the_lead_ended_unseen(spread):
    spread.cut()
    del spread.terminal.screens["lead"]
    spread.check(3)
    spread.back()
    spread.check()
    assert "the lead mac/claude:lead is lost. You lead from now on" in spread.told("box-1/claude:m2")[0]


def test_a_lead_chosen_after_a_cut_is_recorded(spread):
    spread.cut()
    del spread.terminal.screens["lead"]
    spread.check(3)
    spread.back()
    spread.check()
    assert spawn.load_registry()["box-1:m2"].lead is True


def test_the_successor_of_a_lead_whose_row_is_gone_is_told_it_leads(spread):
    spread.check()
    with spawn.changing() as registry:
        del registry["lead"]
    spread.check()
    assert "the lead mac/claude:lead is gone. You lead from now on" in spread.told("box-1/claude:m2")[0]


def test_the_team_is_told_who_follows_a_lead_whose_row_is_gone(spread):
    spread.check()
    with spawn.changing() as registry:
        del registry["lead"]
    spread.check()
    assert "box-1/claude:m2 leads from now on" in spread.told("box-1/claude:m3")[0]


def test_the_successor_of_a_lead_whose_row_is_gone_is_recorded(spread):
    spread.check()
    with spawn.changing() as registry:
        del registry["lead"]
    spread.check()
    assert spawn.load_registry()["box-1:m2"].lead is True


REFUSED = "claude's login was refused on box-1 (API Error: 401): its token is invalid, expired or revoked"


def test_a_member_whose_login_stopped_working_is_reported_to_the_lead(spread):
    spread.terminal.troubles["box-1:m2"] = REFUSED
    spread.check()
    assert f"- box-1/claude:m2 cannot take a turn: {REFUSED}." in spread.told("claude:lead")[0]


def test_a_login_that_stopped_working_on_a_box_names_what_gives_the_token_again(spread):
    spread.terminal.troubles["box-1:m2"] = REFUSED
    spread.check()
    assert "`one-conv live box check box-1 --repair` gives a box its token again." in spread.told("claude:lead")[0]


def test_a_login_that_stopped_working_is_reported_once(spread):
    spread.terminal.troubles["box-1:m2"] = REFUSED
    spread.check(6)
    assert sum("cannot take a turn" in text for text in spread.told("claude:lead")) == 1


def test_a_login_that_stops_working_again_is_reported_again(spread):
    spread.terminal.troubles["box-1:m2"] = REFUSED
    spread.check(2)
    del spread.terminal.troubles["box-1:m2"]
    spread.check(2)
    spread.terminal.troubles["box-1:m2"] = REFUSED
    spread.check(2)
    assert sum("cannot take a turn" in text for text in spread.told("claude:lead")) == 2


def test_a_login_that_stopped_working_here_names_no_box(team):
    team.terminal.troubles["m2"] = "claude has no login on this machine: log it in with `claude auth login`"
    team.check()
    assert "box check" not in team.told("claude:lead")[0]


def test_a_refused_model_on_a_box_is_not_taken_for_a_lost_token(spread):
    spread.terminal.troubles["box-1:m2"] = "codex was refused its model on box-1: the name is wrong"
    spread.check()
    assert "box check" not in spread.told("claude:lead")[0]


def test_a_paused_swarm_is_watched_on(team):
    team.terminal.paused = True
    assert team.check() is True


def test_nobody_is_woken_or_replaced_in_a_paused_swarm(team):
    team.terminal.paused, team.terminal.screens = True, {"lead": IDLE}
    team.check(40)
    assert team.sent == []


# --- the swarm's own statistics -----------------------------------------------------------------------

@pytest.fixture
def split(team):
    """A team whose board holds one claim that two voters contradict each other on."""
    team.terminal.board = [{"seq": seq, "from": by, "created": time.time(), "tags": [pulse.VOTE, "bug"],
                            "text": pulse.vote_text("bug", p, "ran", False, "seen")}
                           for seq, by, p in ((1, "mac/claude:m2", 0.95), (2, "mac/codex:m3", 0.05))]
    return team


def about_bug(team):
    return [text for text in team.told("claude:lead") if "- bug: voters" in text]


def test_the_lead_hears_of_voters_who_contradict_each_other(split):
    split.check(swarm_watch.PULSE_CHECKS)
    assert len(about_bug(split)) == 1


def test_the_lead_hears_of_a_circle_once(split):
    split.check(swarm_watch.PULSE_CHECKS * 3)
    assert len(about_bug(split)) == 1


def test_members_are_not_told_of_circles(split):
    split.check(swarm_watch.PULSE_CHECKS)
    assert split.told("claude:m2") == []


def test_a_board_that_cannot_be_read_does_not_end_the_watch(team):
    team.terminal.board = board.BoardError("relay unreachable")
    assert team.check(swarm_watch.PULSE_CHECKS)
