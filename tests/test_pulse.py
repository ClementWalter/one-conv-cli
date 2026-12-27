"""What a swarm's board says as statistics: pooled votes, claimed work, dry searches, subjects that go in circles."""

import pytest

from one_conv.live import pulse


class Topic:
    """A board topic written post by post, one minute apart."""

    def __init__(self):
        self.posts = []

    def post(self, by, text, *tags, at=None):
        seq = len(self.posts) + 1
        self.posts.append({"seq": seq, "from": by, "text": text, "tags": list(tags), "created": seq * 60.0 if at is None else at})
        return self

    def vote(self, by, item, p, how="ran", found=False, why="seen"):
        return self.post(by, pulse.vote_text(item, p, how, found, why), pulse.VOTE, item)

    def claim(self, by, item, at=None, release=False):
        return self.post(by, pulse.claim_text(item, release=release), pulse.CLAIM, item, at=at)

    def state(self, now=None):
        return pulse.state(self.posts, self.posts[-1]["created"] if now is None else now)

    def item(self, name="bug"):
        return self.state().items[name]


@pytest.fixture
def topic():
    return Topic()


# --- votes ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("p", [0, 0.05, 0.5, 1])
def test_a_vote_reads_back(topic, p):
    topic.vote("mac/claude:a", "bug", p)
    assert pulse.read_vote(topic.posts[0]).p == p


def test_a_vote_keeps_its_reasons_on_several_lines(topic):
    topic.vote("mac/claude:a", "bug", 0.9, why="one\ntwo")
    assert pulse.read_vote(topic.posts[0]).why == "one\ntwo"


@pytest.mark.parametrize("text, tags", [("vote bug: 0.9 (ran)\nseen", ["bug"]), ("I vote for bug", ["vote"]), ("vote bug: 1.7 (ran)\nseen", ["vote"])])
def test_other_posts_are_no_votes(topic, text, tags):
    topic.post("mac/claude:a", text, *tags)
    assert pulse.read_vote(topic.posts[0]) is None


def test_the_last_vote_of_an_agent_counts(topic):
    topic.vote("mac/claude:a", "bug", 0.9).vote("mac/claude:a", "bug", 0.2)
    assert [vote.p for vote in topic.item().votes] == [0.2]


def test_a_changed_mind_does_not_undo_having_found_it(topic):
    topic.vote("mac/claude:a", "bug", 0.9, found=True).vote("mac/claude:a", "bug", 0.2)
    assert topic.item().votes[0].found


def test_one_voter_settles_nothing(topic):
    topic.vote("mac/claude:a", "bug", 1)
    assert topic.item().status == "open"


def test_two_who_ran_it_settle_a_claim(topic):
    topic.vote("mac/claude:a", "bug", 0.95).vote("mac/codex:b", "bug", 0.95)
    assert topic.item().status == "settled"


def test_a_claim_settles_as_false_too(topic):
    topic.vote("mac/claude:a", "bug", 0.03).vote("mac/codex:b", "bug", 0.05)
    assert pulse.verdict(topic.item()).startswith("bug does not hold")


def test_guesses_do_not_settle_a_claim(topic):
    for number in range(8):
        topic.vote(f"mac/claude:{number}", "bug", 0.95, how="guess")
    assert topic.item().status == "open"


def test_agents_on_one_tool_never_weigh_more_than_two(topic):
    for number in range(40):
        topic.vote(f"mac/claude:{number}", "bug", 0.9)
    assert topic.item().weight < 2


def test_another_tool_adds_a_full_voter(topic):
    topic.vote("mac/claude:a", "bug", 0.9).vote("mac/codex:b", "bug", 0.9)
    assert topic.item().weight == 2


def test_voters_who_contradict_each_other_split_a_claim(topic):
    topic.vote("mac/claude:a", "bug", 0.95).vote("mac/claude:b", "bug", 0.95).vote("mac/codex:c", "bug", 0.1)
    assert topic.item().status == "split"


def test_a_guess_contradicts_nobody(topic):
    topic.vote("mac/claude:a", "bug", 0.95).vote("mac/codex:b", "bug", 0.95).vote("mac/codex:c", "bug", 0.1, how="guess")
    assert topic.item().status == "settled"


# --- one claim under two names ------------------------------------------------------------------------

@pytest.fixture
def twins(topic):
    """One bug found by two people under two names."""
    return topic.vote("mac/claude:a", "cap", 0.95, found=True).vote("mac/codex:b", "limit", 0.95, found=True)


def test_joined_names_count_as_one_claim(twins):
    twins.post("mac/claude:a", pulse.same_text("cap", ["limit"]), pulse.SAME, "cap")
    assert [(item.name, item.status) for item in twins.state().items.values()] == [("cap", "settled")]


def test_what_two_people_named_differently_was_found_twice(twins):
    twins.post("mac/claude:a", pulse.same_text("cap", ["limit"]), pulse.SAME, "cap")
    assert twins.state().unseen == (0.0, 0, 1)


def test_a_vote_on_the_old_name_counts_for_the_kept_one(twins):
    twins.post("mac/claude:a", pulse.same_text("cap", ["limit"]), pulse.SAME, "cap").vote("mac/omp:c", "limit", 0.9)
    assert len(twins.item("cap").votes) == 3


def test_names_join_through_each_other(twins):
    twins.post("x", pulse.same_text("cap", ["limit"]), pulse.SAME).post("x", pulse.same_text("quota", ["cap"]), pulse.SAME)
    assert pulse.names(twins.posts) == {"limit": "quota", "cap": "quota"}


def test_joining_both_ways_keeps_the_first_name(twins):
    twins.post("x", pulse.same_text("cap", ["limit"]), pulse.SAME).post("x", pulse.same_text("limit", ["cap"]), pulse.SAME)
    assert pulse.names(twins.posts) == {"limit": "cap"}


def test_too_little_overlap_gives_no_estimate(twins):
    assert "too few found twice to tell what is left" in "\n".join(pulse.lines(twins.state(), "t"))


# --- claimed work -----------------------------------------------------------------------------------

def test_the_first_to_claim_has_the_work(topic):
    topic.claim("mac/claude:a", "build").claim("mac/codex:b", "build")
    assert topic.state().claims["build"].by == "mac/claude:a"


def test_released_work_is_free(topic):
    topic.claim("mac/claude:a", "build").claim("mac/claude:a", "build", release=True)
    assert topic.state().claims == {}


def test_nobody_releases_the_work_of_another(topic):
    topic.claim("mac/claude:a", "build").claim("mac/codex:b", "build", release=True)
    assert topic.state().claims["build"].by == "mac/claude:a"


def test_a_claim_lapses(topic):
    topic.claim("mac/claude:a", "build", at=0.0)
    assert topic.state(now=pulse.CLAIM_SECONDS).claims == {}


def test_a_renewed_claim_lasts(topic):
    topic.claim("mac/claude:a", "build", at=0.0).claim("mac/claude:a", "build", at=pulse.CLAIM_SECONDS - 1.0)
    assert "build" in topic.state(now=pulse.CLAIM_SECONDS + 1.0).claims


# --- how far a search is ------------------------------------------------------------------------------

def test_nobody_found_anything_says_nothing_about_the_rest(topic):
    topic.vote("mac/claude:a", "bug", 0.9)
    assert topic.state().unseen is None


def test_things_found_once_each_mean_many_more_are_out_there(topic):
    for number in range(6):
        topic.vote("mac/claude:a", f"bug-{number}", 0.9, found=True)
    assert topic.state().unseen == (15.0, 6, 0)


def test_things_found_twice_each_mean_little_is_left(topic):
    for number in range(6):
        topic.vote("mac/claude:a", f"bug-{number}", 0.9, found=True).vote("mac/codex:b", f"bug-{number}", 0.9, found=True)
    assert topic.state().unseen == (0.0, 0, 6)


@pytest.fixture
def searched(topic):
    """Five findings in the first minutes, then 25 posts without another over two and a half hours."""
    for number in range(5):
        topic.post("mac/claude:a", f"found {number}", pulse.FINDING)
    for number in range(25):
        topic.post("mac/claude:a", "still looking", at=600.0 + 360 * number)
    return topic


def test_a_search_without_news_is_dry(searched):
    assert searched.state().dry[1] == 25


def test_a_new_finding_ends_the_dry_spell(searched):
    searched.post("mac/codex:b", "found another", pulse.FINDING, at=9300.0)
    assert searched.state().dry is None


# --- circles ------------------------------------------------------------------------------------------

@pytest.fixture
def argued(topic):
    """Twelve posts by four people on one subject."""
    for number in range(12):
        topic.post(f"mac/claude:{number % 4}", "I think", "cache-key")
    return topic


def test_a_subject_many_discuss_is_hot(argued):
    assert argued.state().hot == {"cache-key": (12, 4)}


def test_a_settled_subject_is_not_hot(argued):
    argued.vote("mac/claude:0", "cache-key", 0.97).vote("mac/codex:9", "cache-key", 0.97)
    assert argued.state().hot == {}


def test_an_old_discussion_is_not_hot(argued):
    assert argued.state(now=argued.posts[-1]["created"] + pulse.HOT_SECONDS + 1).hot == {}


@pytest.mark.parametrize("tag", ["decision", "828"])
def test_kinds_and_pull_request_numbers_are_no_subject(topic, tag):
    for number in range(12):
        topic.post(f"mac/claude:{number % 4}", "text", tag)
    assert topic.state().hot == {}


def test_talk_after_a_claim_was_settled_is_late(topic):
    topic.vote("mac/claude:a", "bug", 0.97).vote("mac/codex:b", "bug", 0.97)
    for _ in range(pulse.LATE_POSTS):
        topic.post("mac/claude:c", "I agree", "bug")
    assert topic.state().late == {"bug": pulse.LATE_POSTS}


# --- wording ------------------------------------------------------------------------------------------

def said(topic, reader=""):
    return "\n".join(pulse.lines(topic.state(), "swarm-ab12", reader))


def test_a_reader_who_has_not_voted_does_not_see_the_estimate(topic):
    topic.vote("mac/claude:a", "bug", 0.9)
    assert "bug (1 vote, hidden until yours)" in said(topic, "mac/codex:b")


def test_a_reader_who_voted_sees_the_estimate(topic):
    topic.vote("mac/claude:a", "bug", 0.9)
    assert "bug 0.90 (1 vote, worth 1.0)" in said(topic, "mac/claude:a")


def test_the_data_hides_the_same_estimate(topic):
    topic.vote("mac/claude:a", "bug", 0.9)
    assert pulse.to_json(topic.state(), "mac/codex:b")["items"] == [{"item": "bug", "status": "open", "votes": 1, "hidden": True}]


def test_a_settled_claim_is_shown_to_everybody(topic):
    topic.vote("mac/claude:a", "bug", 0.97).vote("mac/codex:b", "bug", 0.97)
    assert "settled, leave these: bug holds" in said(topic, "mac/omp:c")


def test_a_split_claim_is_told_to_the_lead(topic):
    topic.vote("mac/claude:a", "bug", 0.95).vote("mac/codex:c", "bug", 0.1)
    assert list(pulse.alerts(topic.state())) == ["split bug"]


def test_a_quiet_topic_alerts_nobody(topic):
    topic.vote("mac/claude:a", "bug", 0.95).claim("mac/claude:a", "build")
    assert pulse.alerts(topic.state()) == {}


def test_an_empty_topic_has_a_state():
    assert pulse.state([]).posts == 0
