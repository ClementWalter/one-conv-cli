"""The swarm watcher when a subscription runs out: who takes over, who is woken, and who hears of it."""

import pytest
from test_swarm_watch import IDLE, PROMPT, WORKING, team  # noqa: F401

from one_conv.live import router, spawn, subs, swarm, swarm_watch

NOW = 1_800_000_000.0
LATER = NOW + 7200


@pytest.fixture
def broke(team):  # noqa: F811
    """m2 is out of credit for two hours, and agy can take over from it."""
    team.clock = NOW
    team.watch.now = lambda: team.clock
    team.terminal.spent["m2"] = LATER
    team.terminal.heirs = ["agy"]
    return team


def test_a_member_without_credit_is_relieved(broke):
    broke.check()
    assert spawn.load_registry()["m2"].relieved_by == "agy:m2"


def test_a_member_is_relieved_once(broke):
    broke.terminal.heirs = ["agy", "omp"]
    broke.check(30)
    assert len(broke.terminal.asked) == 1


def test_the_lead_hears_who_took_over(broke):
    broke.check()
    assert "claude:m2 ran out of credit until" in broke.told("claude:lead")[0]


def test_the_lineup_takes_over_first(broke):
    broke.check()
    assert broke.terminal.asked[0][2][0] == swarm.Member("claude")


def test_the_backups_given_are_the_only_ones(broke):
    broke.watch.backups = [swarm.Member("omp")]
    broke.check()
    assert broke.terminal.asked[0][2] == [swarm.Member("omp")]


def test_a_member_whose_credit_is_back_in_a_moment_waits_for_it(broke):
    broke.terminal.spent["m2"] = NOW + 300
    broke.check()
    assert broke.terminal.asked == []


def test_a_member_nobody_can_relieve_is_reported_once(broke):
    broke.terminal.heirs = []
    broke.check(30)
    assert len([text for text in broke.told("claude:lead") if "nobody took over" in text]) == 1


def test_a_member_nobody_could_relieve_is_tried_again(broke):
    broke.terminal.heirs = []
    broke.check(1 + swarm_watch.CREDIT_CHECKS)
    assert len(broke.terminal.asked) == 2


def test_a_member_without_credit_is_not_reported_as_quiet(broke):
    broke.terminal.heirs = []
    broke.terminal.screens["lead"] = WORKING
    broke.check(40)
    assert not [text for text in broke.told("claude:lead") if "Quiet as well: claude:m2" in text]


def test_a_prompt_of_a_member_without_credit_is_left_alone(broke):
    broke.terminal.screens["m2"] = PROMPT
    broke.check(5)
    assert broke.terminal.pressed == []


# --- the lead ---------------------------------------------------------------------------------------


@pytest.fixture
def leaderless(broke):
    """The lead is the one out of credit."""
    broke.terminal.spent = {"lead": LATER}
    return broke


def test_whoever_takes_over_from_the_lead_leads(leaderless):
    leaderless.check()
    assert swarm.lead_of(swarm.members_of("ab12cd", spawn.load_registry())).address == "agy:lead"


def test_whoever_takes_over_from_the_lead_reports_to_the_initiator(leaderless):
    leaderless.check()
    assert (leaderless.terminal.asked[0][1].lead, leaderless.terminal.asked[0][1].initiator) == (True, "claude:boss")


def test_the_team_hears_who_leads_now(leaderless):
    leaderless.check()
    assert "It leads from now on" in leaderless.told("claude:m2")[0]


def test_a_lead_nobody_can_relieve_hands_over_to_a_member_that_works(leaderless):
    leaderless.terminal.heirs = []
    leaderless.check()
    assert swarm.lead_of(swarm.members_of("ab12cd", spawn.load_registry())).tmux in ("m2", "m3")


# --- credit that is back ----------------------------------------------------------------------------


def test_a_member_nobody_relieved_is_woken_when_its_limit_starts_over(broke):
    broke.terminal.heirs = []
    broke.check()
    broke.clock = LATER + swarm_watch.RESET_MARGIN
    broke.check(swarm_watch.CREDIT_CHECKS)
    assert "carry on with your task where it stopped" in broke.told("claude:m2")[0]


def test_a_relieved_member_gets_its_own_messages_again(broke):
    broke.check()
    broke.clock = LATER + swarm_watch.RESET_MARGIN
    broke.check(swarm_watch.CREDIT_CHECKS)
    assert broke.terminal.reinstated == ["m2"]


def test_a_relieved_member_is_told_who_has_its_work(broke):
    broke.check()
    broke.clock = LATER + swarm_watch.RESET_MARGIN
    broke.check(swarm_watch.CREDIT_CHECKS)
    assert "agy:m2 took over your work" in broke.told("claude:m2")[0]


def test_a_member_is_woken_early_when_its_limit_was_raised(broke):
    broke.terminal.heirs = []
    broke.check()
    broke.terminal.subs = [subs.Sub("claude", subs.OK)]
    broke.check(swarm_watch.CREDIT_CHECKS)
    assert len(broke.told("claude:m2")) == 1


def test_a_member_that_works_again_by_itself_gets_its_messages_again(broke):
    broke.check()
    broke.terminal.spent = {}
    broke.check()
    assert broke.terminal.reinstated == ["m2"]


# --- a whole swarm without credit -------------------------------------------------------------------


@pytest.fixture
def still(broke):
    """Every member is out, and nobody can take over."""
    broke.terminal.spent = dict.fromkeys(("lead", "m2", "m3"), LATER)
    broke.terminal.heirs = []
    return broke


def test_a_swarm_without_any_credit_is_not_over(still):
    assert still.check(20) is True


def test_the_person_hears_once_that_the_swarm_stands_still(still):
    still.check(40)
    assert len([text for text in still.told(router.USER) if "stands still" in text]) == 1


def test_a_swarm_that_stood_still_goes_on_by_itself(still):
    still.check()
    still.clock = LATER + swarm_watch.RESET_MARGIN
    still.check(swarm_watch.CREDIT_CHECKS)
    assert [len(still.told(f"claude:{name}")) for name in ("lead", "m2", "m3")] == [1, 1, 1]


# --- a subscription about to run out ----------------------------------------------------------------


def test_the_lead_is_warned_once_that_a_subscription_runs_low(team):  # noqa: F811
    team.terminal.screens["lead"] = IDLE
    team.terminal.subs = [subs.Sub("claude", subs.LOW, windows=(subs.Window("week", 93, LATER),)), subs.Sub("agy", subs.OK)]
    team.check(12)
    assert len([text for text in team.told("claude:lead") if "about to run out" in text]) == 1
