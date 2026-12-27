"""`one-conv board` and the board MCP tools against a real relay: read positions, dry runs, files, refusals."""

import asyncio
import hashlib
import json

import pytest
from click.testing import CliRunner
from mcp import Client

from one_conv import board, board_cli, mcp_server
from one_conv.live import pulse, router
from one_conv.live.model import LiveSession
from one_conv_cli import cli
from test_live_hub import call, hub  # noqa: F401  (fixture)

pytest.importorskip("uvicorn")

SESSION = LiveSession("claude", "aaa", title="release work")


@pytest.fixture
def relay(hub, monkeypatch):
    """This machine is node `mac` on a relay where it published claude:aaa; the CLI caller is the person."""
    state, url = hub
    token = state.add_token("mac")
    call(url, "/v1/sessions", token, "PUT", {"sessions": [{"address": "claude:aaa", "name": "lead"}]})
    monkeypatch.setenv("ONE_CONV_HUB_URL", url)
    monkeypatch.setenv("ONE_CONV_HUB_TOKEN", token)
    monkeypatch.setenv("ONE_CONV_HUB_NODE", "mac")
    monkeypatch.setattr(board_cli, "_session", lambda: None)
    monkeypatch.setattr(router, "origin", lambda interactive, pid=None: "user")
    monkeypatch.setattr(router, "whoami", lambda explicit=None, meta=None, pid=None: SESSION)
    return url, token


@pytest.fixture
def no_relay(monkeypatch):
    for name in ("ONE_CONV_HUB_URL", "ONE_CONV_HUB_TOKEN", "ONE_CONV_HUB_NODE"):
        monkeypatch.delenv(name, raising=False)


def run(*args, stdin=None):
    return CliRunner().invoke(cli, ["board", *args], input=stdin)


def posted(*args):
    """Post as the person and return the receipt."""
    return json.loads(run("post", *args, "--yes", "--json").output)


def read_json(*args):
    return json.loads(run("read", *args, "--json").output)


def test_without_a_relay_the_board_refuses(no_relay):
    assert "no relay configured" in run("topics").output


def test_without_a_relay_a_dry_run_refuses_too(no_relay):
    assert run("post", "release", "hello").exit_code == 1


def test_a_dry_run_posts_nothing(relay):
    run("post", "release", "hello")
    assert run("topics", "--json").output.strip() == "[]"


def test_a_dry_run_names_the_author(relay):
    assert "from:     user" in run("post", "release", "hello").output


def test_a_post_reads_back(relay):
    posted("release", "ship monday")
    assert [p["text"] for p in read_json("release", "--as", "box-reader")["posts"]] == ["ship monday"]


def test_the_person_posts_as_user(relay):
    posted("release", "ship monday")
    assert read_json("release", "--as", "other")["posts"][0]["from"] == "mac/user"


def test_reading_marks_posts_read(relay):
    posted("release", "one")
    run("read", "release", "--as", "r")
    assert read_json("release", "--as", "r")["posts"] == []


def test_peek_leaves_posts_unread(relay):
    posted("release", "one")
    run("read", "release", "--as", "r", "--peek")
    assert len(read_json("release", "--as", "r")["posts"]) == 1


def test_all_shows_read_posts_again(relay):
    posted("release", "one")
    run("read", "release", "--as", "r")
    assert [p["text"] for p in read_json("release", "--as", "r", "--all")["posts"]] == ["one"]


def test_all_keeps_the_newest(relay):
    for text in ("one", "two", "three"):
        posted("release", text)
    assert [p["text"] for p in read_json("release", "--all", "--limit", "2")["posts"]] == ["two", "three"]


def test_reading_one_tag_leaves_other_posts_unread(relay):
    posted("release", "a decision", "--tag", "decision")
    posted("release", "a finding", "--tag", "finding")
    run("read", "release", "--as", "r", "--tag", "decision")
    assert [p["text"] for p in read_json("release", "--as", "r")["posts"]] == ["a decision", "a finding"]


def test_readers_keep_their_own_positions(relay):
    posted("release", "one")
    run("read", "release", "--as", "first")
    assert len(read_json("release", "--as", "second")["posts"]) == 1


def test_topics_count_unread_posts_per_reader(relay):
    posted("release", "one")
    posted("release", "two")
    assert json.loads(run("topics", "--as", "r", "--json").output)[0]["unread"] == 2


def test_the_posters_own_post_is_not_unread_for_it(relay):
    posted("release", "one")
    assert json.loads(run("topics", "--json").output)[0]["unread"] == 0


def test_reading_an_unknown_topic_says_so(relay):
    assert "no topic named nowhere" in run("read", "nowhere").output


def test_a_malformed_topic_is_refused_before_posting(relay):
    assert "A topic is" in run("post", "Release", "hi", "--yes").output


def test_text_over_32kb_is_refused_before_posting(relay):
    assert "at most 32768 bytes" in run("post", "release", "x" * 40_000, "--yes").output


def test_a_post_reads_its_text_from_stdin(relay):
    run("post", "release", "--stdin", "--yes", stdin="from stdin\n")
    assert read_json("release", "--as", "r")["posts"][0]["text"] == "from stdin\n"


def test_reposting_the_same_note_is_stored_once(relay):
    posted("release", "once")
    assert posted("release", "once")["duplicate"] is True


@pytest.fixture
def attached(relay, tmp_path):
    """A post on `release` carrying data.bin; returns its file id and bytes."""
    data = bytes(range(256)) * 40
    (tmp_path / "data.bin").write_bytes(data)
    posted("release", "the data", "--file", str(tmp_path / "data.bin"))
    return read_json("release", "--as", "r", "--peek")["posts"][0]["files"][0]["id"], data


def test_a_file_downloads_byte_identical(attached, tmp_path):
    file_id, data = attached
    run("get", "release", file_id, "-o", str(tmp_path / "copy.bin"))
    assert (tmp_path / "copy.bin").read_bytes() == data


def test_a_download_reports_the_sha256(attached, tmp_path):
    file_id, data = attached
    result = json.loads(run("get", "release", file_id, "-o", str(tmp_path / "copy.bin"), "--json").output)
    assert result["sha256"] == hashlib.sha256(data).hexdigest()


def test_a_download_from_a_read_only_folder_lands_in_downloads(attached, tmp_path, monkeypatch):
    file_id, data = attached
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o555)
    monkeypatch.chdir(locked)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    run("get", "release", file_id)
    assert (tmp_path / "home" / "Downloads" / "data.bin").read_bytes() == data


def test_a_download_never_overwrites_without_force(attached, tmp_path):
    file_id, _ = attached
    (tmp_path / "copy.bin").write_text("mine")
    run("get", "release", file_id, "-o", str(tmp_path / "copy.bin"))
    assert (tmp_path / "copy.bin").read_text() == "mine"


def test_a_missing_file_is_refused_before_posting(relay, tmp_path):
    assert "is not a file" in run("post", "release", "x", "--file", str(tmp_path / "nope"), "--yes").output


def test_five_files_are_refused_before_posting(relay, tmp_path):
    paths = []
    for index in range(5):
        (tmp_path / f"f{index}").write_text("x")
        paths += ["--file", str(tmp_path / f"f{index}")]
    assert "at most 4 files" in run("post", "release", "x", *paths, "--yes").output


def test_search_finds_a_post(relay):
    posted("release", "rollback is a config flip")
    assert [p["text"] for p in json.loads(run("search", "rollback", "--json").output)] == ["rollback is a config flip"]


def test_rm_without_yes_deletes_nothing(relay):
    receipt = posted("release", "gone?")
    run("rm", "release", receipt["id"])
    assert len(read_json("release", "--as", "r")["posts"]) == 1


def test_rm_hides_the_post(relay):
    receipt = posted("release", "gone")
    run("rm", "release", receipt["id"], "--yes")
    assert read_json("release", "--as", "r")["posts"] == []


def test_the_feed_line_names_new_posts_in_a_known_topic(relay):
    posted("release", "one")
    run("read", "release", "--as", "r")
    posted("release", "two")
    assert board.unread_lines("r") == ["board: 1 new post in release"]


def test_local_feed_shows_the_board_line(relay):
    posted("release", "one")
    run("read", "release", "--as", "claude:aaa")
    posted("release", "two")
    result = CliRunner().invoke(cli, ["local", "feed", "--as", "claude:aaa", "--json"])
    assert json.loads(result.output)["board"] == ["board: 1 new post in release"]


def test_the_feed_is_silent_for_topics_the_reader_never_touched(relay):
    posted("release", "one")
    assert board.unread_lines("stranger") == []


def call_tool(tool, arguments):
    """(is_error, structured result or error text) of one in-process MCP tool call."""
    async def go():
        async with Client(mcp_server.create_server()) as client:
            result = await client.call_tool(tool, arguments)
            if result.is_error:
                return True, " ".join(getattr(item, "text", "") for item in result.content)
            return False, result.structured_content
    return asyncio.run(go())


def test_board_post_tool_posts_as_the_calling_session(relay):
    call_tool("board_post", {"topic": "release", "text": "from an agent"})
    assert read_json("release", "--as", "r")["posts"][0]["from"] == "mac/claude:aaa"


def test_board_post_tool_attaches_a_local_file(relay, tmp_path):
    (tmp_path / "notes.md").write_text("# notes")
    call_tool("board_post", {"topic": "release", "text": "notes", "files": [str(tmp_path / "notes.md")]})
    assert read_json("release", "--as", "r")["posts"][0]["files"][0]["name"] == "notes.md"


def test_board_read_tool_marks_posts_read_for_the_session(relay):
    posted("release", "one")
    call_tool("board_read", {"topic": "release"})
    assert call_tool("board_read", {"topic": "release"})[1]["posts"] == []


def test_board_read_tool_peek_leaves_posts_unread(relay):
    posted("release", "one")
    call_tool("board_read", {"topic": "release", "peek": True})
    assert len(call_tool("board_read", {"topic": "release"})[1]["posts"]) == 1


def test_board_topics_tool_lists_unread_counts(relay):
    posted("release", "one")
    assert call_tool("board_topics", {})[1]["topics"][0]["unread"] == 1


def test_board_search_tool_finds_a_post(relay):
    posted("release", "rollback is a config flip")
    assert len(call_tool("board_search", {"query": "rollback"})[1]["posts"]) == 1


def test_a_board_tool_refusal_tells_the_agent_why(relay):
    assert "A topic is" in call_tool("board_post", {"topic": "Bad Topic", "text": "x"})[1]


def test_a_session_started_after_the_last_publication_can_post_at_once(relay, monkeypatch):
    monkeypatch.setattr(router, "list_all", lambda harness=None: [LiveSession("claude", "fresh")])
    receipt = board.post(board.plan("swarm-ab12", "hello"), "claude:fresh", "fresh", "claude:fresh")
    assert receipt["from"] == "claude:fresh"


def test_an_unknown_sender_is_still_refused(relay, monkeypatch):
    monkeypatch.setattr(router, "list_all", lambda harness=None: [])
    with pytest.raises(board.BoardError, match="this node published"):
        board.post(board.plan("swarm-ab12", "hello"), "claude:ghost", "ghost", "claude:ghost")


# --- votes, claimed work, and where a topic stands ------------------------------------------------------

OTHER = LiveSession("codex", "bbb", title="second opinion")


@pytest.fixture
def two_agents(relay, monkeypatch):
    """`act(session, *args)` runs a board command as that agent; both are published by this node."""
    url, token = relay
    call(url, "/v1/sessions", token, "PUT", {"sessions": [{"address": "claude:aaa"}, {"address": "codex:bbb"}]})

    def act(session, *args):
        monkeypatch.setattr(board_cli, "_session", lambda: session)
        return run(*args)
    return act


def vote(act, session, p, item="bug"):
    return act(session, "vote", "release", item, str(p), "seed 7 breaks it", "--how", "ran", "--yes")


def test_a_vote_without_yes_posts_nothing(two_agents):
    two_agents(SESSION, "vote", "release", "bug", "0.9", "seen", "--how", "ran")
    assert run("topics", "--json").output.strip() == "[]"


def test_a_vote_says_where_the_claim_stands(two_agents):
    assert "bug is open at 0.90: 1 votes" in vote(two_agents, SESSION, 0.9).output


def test_two_votes_settle_a_claim(two_agents):
    vote(two_agents, SESSION, 0.96)
    assert "bug is settled" in vote(two_agents, OTHER, 0.96).output


def test_a_mind_changed_back_counts(two_agents):
    for p in (0.9, 0.2, 0.9):
        result = vote(two_agents, SESSION, p)
    assert "bug is open at 0.90" in result.output


@pytest.mark.parametrize("p", ["1.2", "-1"])
def test_a_vote_is_a_probability(two_agents, p):
    assert "from 0 to 1" in two_agents(SESSION, "vote", "release", "bug", "--how", "ran", "--", p, "seen").output


def test_a_vote_names_a_claim_not_a_kind_of_post(two_agents):
    assert "Name it in one lowercase word" in vote(two_agents, SESSION, 0.9, item="decision").output


def test_a_vote_on_an_open_claim_is_hidden_from_who_has_not_voted(two_agents):
    vote(two_agents, SESSION, 0.9)
    assert "seed 7" not in two_agents(OTHER, "read", "release", "--all", "--full").output


def test_search_hides_the_same_vote(two_agents):
    vote(two_agents, SESSION, 0.9)
    assert "0.9" not in two_agents(OTHER, "search", "seed 7").output


def test_a_vote_shows_the_others_afterwards(two_agents):
    vote(two_agents, SESSION, 0.9)
    assert "0.90 ran   mac/claude:aaa: seed 7 breaks it" in vote(two_agents, OTHER, 0.7).output


def test_the_person_reads_every_vote(two_agents):
    vote(two_agents, SESSION, 0.9)
    assert "seed 7" in two_agents(None, "read", "release", "--all").output


def test_state_hides_an_estimate_until_the_agent_voted(two_agents):
    vote(two_agents, SESSION, 0.9)
    assert "bug (1 vote, hidden until yours)" in two_agents(OTHER, "state", "release").output


def test_state_open_shows_it(two_agents):
    vote(two_agents, SESSION, 0.9)
    assert "bug 0.90" in two_agents(OTHER, "state", "release", "--open").output


@pytest.fixture
def several(relay, monkeypatch):
    """Post votes from lines of text as the person; returns the result."""
    return lambda text: run("vote", "release", "--stdin", "--yes", stdin=text)


def test_several_votes_go_in_one_command(several):
    several("bug 0.9 ran found seed 7\n\nleak 0.4 read line 40\n")
    assert list(board.state("release").items) == ["bug", "leak"]


def test_a_line_says_who_found_it(several):
    several("bug 0.9 ran found seed 7")
    assert board.state("release").items["bug"].votes[0].found


def test_a_line_without_the_word_found_was_not_found(several):
    several("bug 0.9 ran foundations are fine")
    assert board.state("release").items["bug"].votes[0].why == "foundations are fine"


def test_one_bad_line_posts_nothing(several):
    several("bug 0.9 ran seed 7\nleak maybe read line 40")
    assert run("topics", "--json").output.strip() == "[]"


def test_a_vote_without_its_grounds_is_refused(two_agents):
    assert "or --stdin" in two_agents(SESSION, "vote", "release", "bug", "0.9", "seen", "--yes").output


def test_two_names_for_one_claim_are_joined(several):
    several("cap 0.9 ran found a\nlimit 0.8 ran found b")
    run("same", "release", "cap", "limit", "--yes")
    assert list(board.state("release").items) == ["cap"]


def test_a_vote_on_the_old_name_says_where_the_kept_one_stands(several):
    several("cap 0.9 ran a\nlimit 0.8 ran b")
    run("same", "release", "cap", "limit", "--yes")
    assert "cap is open at 0.70" in several("limit 0.7 ran c").output


def test_a_joined_vote_stays_hidden_from_who_has_not_voted(two_agents):
    vote(two_agents, SESSION, 0.9, item="cap")
    vote(two_agents, SESSION, 0.9, item="limit")
    two_agents(SESSION, "same", "release", "cap", "limit", "--yes")
    assert "seed 7" not in two_agents(OTHER, "read", "release").output


def test_a_name_nobody_voted_on_cannot_be_joined(several):
    several("cap 0.9 ran a")
    assert "Nobody voted on limit" in run("same", "release", "cap", "limit", "--yes").output


def claim(act, session, *args):
    return act(session, "claim", "release", "build", *args, "--yes")


def test_claimed_work_is_refused_to_another_agent(two_agents):
    claim(two_agents, SESSION)
    assert claim(two_agents, OTHER).exit_code == 1


def test_free_work_can_be_claimed_on_a_new_topic(two_agents):
    assert claim(two_agents, SESSION).exit_code == 0


def test_a_topic_without_posts_has_no_state(two_agents):
    assert "no topic named release" in two_agents(SESSION, "state", "release").output


def test_the_refusal_names_who_has_it(two_agents):
    claim(two_agents, SESSION, "both branches")
    assert "build is taken by mac/claude:aaa" in claim(two_agents, OTHER).output


def test_an_agent_can_renew_its_claim(two_agents):
    claim(two_agents, SESSION)
    assert claim(two_agents, SESSION).output == "yours: build\n"


def test_released_work_can_be_claimed_again_at_once(two_agents):
    for extra in ((), ("--release",), ()):
        claim(two_agents, SESSION, *extra)
    assert claim(two_agents, OTHER).exit_code == 1


def test_the_loser_of_a_race_is_refused(two_agents, monkeypatch):
    claim(two_agents, SESSION)
    states = [pulse.state([]), board.state("release")]
    monkeypatch.setattr(board, "state", lambda topic: states.pop(0))
    assert claim(two_agents, OTHER).exit_code == 1


def test_all_repeats_only_the_first_words_of_what_was_read(relay):
    posted("release", "word " * 200)
    run("read", "release", "--as", "r")
    assert len(read_json("release", "--as", "r", "--all")["posts"][0]["text"]) == 160


def test_full_repeats_it_all(relay):
    posted("release", "word " * 200)
    run("read", "release", "--as", "r")
    assert len(read_json("release", "--as", "r", "--all", "--full")["posts"][0]["text"]) == 1000


def test_all_shows_unread_posts_in_full(relay):
    posted("release", "word " * 200)
    assert len(read_json("release", "--as", "r", "--all")["posts"][0]["text"]) == 1000


def test_one_post_is_read_by_its_number(relay):
    posted("release", "one")
    seq = posted("release", "two")["seq"]
    posted("release", "three")
    assert [p["text"] for p in read_json("release", "--post", str(seq))["posts"]] == ["two"]


def test_a_number_without_a_post_is_refused(relay):
    posted("release", "one")
    assert "No live post #999" in run("read", "release", "--post", "999").output


@pytest.fixture
def announced(relay, monkeypatch):
    """The characters each of `people` gets of a post of 3000."""
    sent = []
    monkeypatch.setattr(router, "send", lambda target, message, *a, **k: sent.append(message) or {"status": "delivered"})

    def to(people):
        prepared = board.plan("release", "x" * 3000)
        board.announce(prepared, {"seq": 7}, [f"claude:{n}" for n in range(people)], None, "user")
        return sent[0].count("x")
    return to


def test_a_post_reaches_a_few_people_whole(announced):
    assert announced(board.BROADCAST - 1) >= 3000


def test_a_post_to_many_reaches_them_as_its_beginning(announced):
    assert announced(board.BROADCAST) < 800


def test_the_state_tool_answers_in_words(relay):
    posted("release", "ship it", "--tag", "decision")
    assert "decision #1: ship it" in call_tool("board_state", {"topic": "release"})[1]["summary"]


def test_the_vote_tool_says_where_the_claim_stands(relay):
    answer = call_tool("board_vote", {"topic": "release", "votes": [{"item": "bug", "probability": 0.9, "why": "seen", "how": "ran"}]})
    assert answer[1]["claims"][0]["status"] == "open"


def test_the_claim_tool_takes_the_work(relay):
    call_tool("board_claim", {"topic": "release", "work": "build"})
    assert board.state("release").claims["build"].by == "mac/claude:aaa"


def test_the_read_tool_returns_one_post(relay):
    seq = posted("release", "one")["seq"]
    assert call_tool("board_read", {"topic": "release", "posts": [seq]})[1]["posts"][0]["text"] == "one"
