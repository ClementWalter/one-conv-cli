"""A swarm run like a company: its charter, its departments, who is hired into it, and the limits nobody may invent."""

import json

import pytest
from click.testing import CliRunner

from one_conv import board
from one_conv.live import charter, org, router, spawn, spawn_remote, swarm, swarm_watch
from one_conv.live.cli import build_live_group
from one_conv.live.model import LiveSession

LEAD = LiveSession("claude", "11111111-1111-4111-8111-111111111111")
COMPANY = charter.Charter("ab12cd", "port the parser", "auto", "claude:boss")
VALIDATION = charter.Charter("dd0001", "review the parser", department="validation", parent="ab12cd")


def brief(which=COMPANY, role="", task="write the lexer"):
    return charter.hire_brief(which, "claude:lead", role, task)


# --- limits nobody asked for --------------------------------------------------------------------------


@pytest.mark.parametrize("goal", [
    "Port it with at most 6 members.",
    "The team has a maximum of eight agents.",
    "Hire up to 4 new members.",
    "Work as a team of 5 people at most.",
    "Do not hire.",
    "Never start nested swarms.",
    "No sub-swarms please.",
    "Hire nobody.",
    "Team size is limited.",
    "Au plus 6 agents.",
])
def test_a_limit_on_people_is_found(goal):
    assert charter.limits_in(goal)


@pytest.mark.parametrize("goal", [
    "Bring latency down to at most 5 ms.",
    "Support up to 10 users per room.",
    "Do not start the server twice.",
    "Never spawn a process per request: use the pool.",
    "Four agents already tried and failed; find out why.",
    "Limit each file to 300 lines.",
    "Run no more than 4 test workers.",
    "Open one browser per member at most.",
])
def test_a_limit_on_something_else_is_none(goal):
    assert charter.limits_in(goal) == []


# --- the brief of a hire ------------------------------------------------------------------------------


def test_a_hire_gets_the_goal():
    assert "here's the goal of the task: port the parser" in brief()


def test_a_hire_gets_its_own_task_last():
    assert brief().endswith("Your own task, from claude:lead:\n\nwrite the lexer")


def test_a_hire_is_told_its_role():
    assert "as lexer author" in brief(role="lexer author")


def test_a_hire_hires_in_the_mode_of_the_swarm():
    assert "--mode auto --brief" in brief()


def test_a_hire_gets_the_users_own_prompt():
    own = charter.Charter("ab12cd", "port it", prompt="Whisper. {goal}")
    assert "Whisper. port it" in brief(own)


def test_a_hire_is_told_that_nobody_set_a_limit():
    assert "Nobody set a limit on how many you are" in brief()


def test_a_hire_is_told_to_keep_the_users_limits():
    assert "are the user's own words: keep them" in brief(charter.Charter("ab12cd", "at most 3 agents", user_limits=True))


def test_a_hire_of_a_department_gets_its_mission():
    assert "You validate, and you build nothing." in brief(VALIDATION)


def test_a_hire_of_a_department_gets_the_goal_it_serves():
    charter.save(COMPANY)
    assert "That swarm's goal, which yours serves: port the parser" in brief(VALIDATION)


def test_the_brief_of_a_hire_is_not_read_as_a_founders():
    assert swarm.read_brief(brief()) is None


def test_the_brief_of_a_departments_founder_still_reads_back():
    text = swarm.brief(swarm.DEFAULT_PROMPT, "review it", "dd0001", 1, [swarm.Member("claude")], "claude:lead", "/w",
                       place=charter.above(VALIDATION, COMPANY) + charter.limits(VALIDATION))
    assert (swarm.read_brief(text).goal, swarm.read_brief(text).labels) == ("review it", {1: "claude"})


# --- the charter on other machines ----------------------------------------------------------------------


@pytest.fixture
def wall(monkeypatch):
    """The board, as a list of posts."""
    posts = []
    monkeypatch.setattr(board, "post", lambda prepared, *a, **kw: posts.append(prepared) or {"seq": 1})
    monkeypatch.setattr(board, "read", lambda topic, reader, tags, limit, peek, show_all: {
        "posts": [post for post in posts if post["topic"] == topic and set(tags) <= set(post["tags"])]})
    return posts


def test_a_charter_is_found_on_the_board(wall):
    charter.publish(COMPANY, None, "user")
    assert charter.load("ab12cd") == COMPANY


def test_a_charter_of_another_swarm_is_not_taken(wall):
    charter.publish(COMPANY, None, "user")
    wall[0]["topic"] = "swarm-ffffff"
    assert charter.load("ffffff") is None


def test_a_swarm_without_a_charter_has_none(wall):
    assert charter.load("ab12cd") is None


def test_a_charter_without_a_relay_stays_here(monkeypatch):
    def no_relay(*a, **kw):
        raise board.BoardError("no relay")
    monkeypatch.setattr(board, "read", no_relay)
    charter.save(COMPANY)
    assert charter.load("ab12cd") == COMPANY


def test_a_long_goal_still_fits_a_post(wall):
    charter.publish(charter.Charter("ab12cd", "é" * 60_000), None, "user")
    assert len(wall) == 1


# --- `live swarm` and `live spawn` ------------------------------------------------------------------------


@pytest.fixture
def office(monkeypatch, tmp_path, wall):
    """The lead of ab12cd at the command line; `started` holds the first prompt of each agent it starts."""
    started = []
    spawn.record(spawn.Spawned("lead", "claude", "/w", LEAD.address, swarm="ab12cd", lead=True))
    charter.save(COMPANY)

    def start(harness, command, cwd, name, timeout, by="", swarm_id="", exact_name=False, started_at=None):
        started.append(command.argv[-1])
        session = LiveSession(harness, f"2222222{len(started)}-2222-4222-8222-222222222222")
        row = spawn.Spawned(name, harness, cwd, session.address, by, 2.0, swarm=swarm_id)
        spawn.record(row)
        return row, session
    monkeypatch.setattr(spawn, "start_agent", start)
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: False)
    monkeypatch.setattr(swarm_watch, "start", lambda *a: None)
    monkeypatch.setattr(router, "send", lambda *a, **kw: {"status": "delivered"})
    monkeypatch.setattr(router, "node_name", lambda: None)
    monkeypatch.setattr(router, "whoami", lambda *a, **kw: LEAD)

    class Office:
        def __init__(self):
            self.started = started

        def run(self, *args):
            return CliRunner().invoke(build_live_group(["one-conv"]), [*args, "--cwd", str(tmp_path), "--yes"])
    return Office()


def test_an_invented_limit_starts_no_swarm(office):
    office.run("swarm", "port it with at most 4 agents", "--agent", "cursor")
    assert office.started == []


def test_an_invented_limit_is_quoted(office):
    assert "'at most 4 agents'" in office.run("swarm", "port it with at most 4 agents", "--agent", "cursor").output


def test_the_users_limit_starts_the_swarm(office):
    office.run("swarm", "port it with at most 4 agents", "--agent", "cursor", "--user-limits")
    assert "are the user's own words" in office.started[0]


def test_a_limit_typed_at_a_terminal_is_the_users(office, monkeypatch):
    monkeypatch.setattr(router, "whoami", lambda *a, **kw: None)
    office.run("swarm", "port it with at most 4 agents", "--agent", "cursor")
    assert "are the user's own words" in office.started[0]


def test_a_department_is_told_its_mission_and_its_company(office):
    office.run("swarm", "review it", "--dept", "validation", "--agent", "cursor")
    assert "You are the validation department of swarm ab12cd" in office.started[0]


def test_a_department_reports_to_whoever_started_it(office):
    office.run("swarm", "review it", "--dept", "validation", "--agent", "cursor")
    assert f"tool to `{LEAD.address}`, the task initiator" in office.started[0]


def test_a_department_needs_a_swarm_above_it(office, monkeypatch):
    monkeypatch.setattr(router, "whoami", lambda *a, **kw: LiveSession("claude", "33333333-3333-4333-8333-333333333333"))
    assert "you are in none" in office.run("swarm", "review it", "--dept", "validation", "--agent", "cursor").output


def test_the_charter_of_a_new_swarm_is_posted(office, wall):
    office.run("swarm", "review it", "--dept", "validation", "--agent", "cursor")
    assert "the validation department of swarm ab12cd" in wall[0]["text"]


def test_an_agent_spawned_by_a_member_gets_the_charter(office):
    office.run("spawn", "cursor", "--brief", "write the lexer")
    assert "You join swarm ab12cd" in office.started[0]


def test_an_agent_spawned_by_a_member_still_names_who_started_it(office):
    office.run("spawn", "cursor", "--brief", "write the lexer")
    assert spawn.started_by(office.started[0]) == LEAD.address


def test_an_agent_spawned_outside_a_swarm_gets_its_brief_only(office, monkeypatch):
    monkeypatch.setattr(router, "whoami", lambda *a, **kw: None)
    office.run("spawn", "cursor", "--brief", "write the lexer")
    assert office.started == ["write the lexer"]


def test_the_role_of_a_hire_is_recorded(office):
    office.run("spawn", "cursor", "--role", "lexer author", "--brief", "write the lexer")
    assert [row.role for row in spawn.load_registry().values()] == ["", "lexer author"]


# --- the organization chart -----------------------------------------------------------------------------


@pytest.fixture
def staff(monkeypatch):
    """ab12cd with a hire on box-1, whose validation department dd0001 has one member; box-2 does not answer."""
    mac = [
        {"tmux": "lead", "node": "mac", "harness": "claude", "address": "mac/claude:l", "swarm": "ab12cd", "lead": True, "running": True,
         "busy": True, "started": 1.0, "tokens": {"opus": {"input": 1200, "cached": 0, "output": 30}}},
        {"tmux": "box-1:far", "node": "box-1", "swarm": "ab12cd", "role": "lexer author"},
        {"tmux": "v1", "node": "mac", "harness": "codex", "address": "mac/codex:v", "by": "mac/claude:l", "swarm": "dd0001", "running": True,
         "spent": 0.0, "started": 3.0, "tokens": {"opus": {"input": 800, "cached": 0, "output": 10}}}]
    far = [{"tmux": "far", "node": "box-1", "harness": "agy", "address": "box-1/agy:f", "swarm": "ab12cd", "running": True, "started": 2.0}]
    monkeypatch.setattr(spawn_remote, "described", lambda tokens=False: mac)
    monkeypatch.setattr(spawn_remote, "own_node", lambda: "mac")
    monkeypatch.setattr(org, "_others", lambda: ["box-1", "box-2"])

    def call(node, kind, **kw):
        if node == "box-2":
            raise org.remote.Unreachable("cut")
        return {"rows": far}
    monkeypatch.setattr(org.remote, "call", call)
    charter.save(COMPANY)
    charter.save(VALIDATION)


def test_the_chart_names_the_people_of_a_swarm_on_every_machine(staff):
    assert [person["address"] for person in org.chart("ab12cd").people] == ["mac/claude:l", "box-1/agy:f"]


def test_the_chart_keeps_the_role_known_where_an_agent_was_hired(staff):
    assert org.chart("ab12cd").people[1]["role"] == "lexer author"


def test_the_chart_puts_a_department_under_its_company(staff):
    assert [team.department for team in org.chart("ab12cd").teams] == ["validation"]


def test_the_chart_says_where_each_one_stands(staff):
    assert [person["status"] for person in org.chart("ab12cd").everybody()] == ["busy", "idle", "out of credit"]


def test_the_chart_names_the_machines_that_are_missing(staff):
    assert org.lines(org.chart("ab12cd"))[-1] == "box-2 did not answer: its agents are missing here"


def test_the_chart_adds_up_tokens_by_model(staff):
    assert "total: opus 2k in, 40 out" in org.lines(org.chart("ab12cd", True), True)


def test_a_department_is_not_listed_as_a_swarm_of_its_own(staff):
    assert org.running() == ["ab12cd"]


def test_a_swarm_nobody_tracks_has_no_chart(staff):
    assert org.chart("ffffff") is None


def test_live_org_prints_the_company(staff):
    assert "validation department, swarm dd0001: review the parser" in CliRunner().invoke(build_live_group(["one-conv"]), ["org", "ab12cd"]).output


def test_live_org_json_nests_the_departments(staff):
    found = json.loads(CliRunner().invoke(build_live_group(["one-conv"]), ["org", "ab12cd", "--json"]).output)
    assert found[0]["teams"][0]["id"] == "dd0001"


# --- a post addressed to somebody -----------------------------------------------------------------------


def test_a_post_to_the_lead_reaches_it(staff):
    assert board.recipients("swarm-ab12cd", ["lead"], "agy:f") == ["mac/claude:l"]


def test_a_post_to_the_team_reaches_everybody_but_its_author(staff):
    assert board.recipients("swarm-ab12cd", ["team"], "claude:l") == ["box-1/agy:f"]


def test_a_post_to_the_lead_needs_a_swarms_topic(staff):
    with pytest.raises(board.BoardError, match="need a swarm's topic"):
        board.recipients("release", ["lead"])


def test_an_address_is_taken_as_it_is():
    assert board.recipients("release", ["@anna", "codex:x", "@anna"]) == ["@anna", "codex:x"]


def test_an_announced_post_is_sent_in_full(monkeypatch):
    sent = []
    monkeypatch.setattr(router, "send", lambda target, text, *a, **kw: sent.append((target, text)) or {"status": "delivered"})
    board.announce({"topic": "release", "text": "ship it", "tags": ["decision"], "files": []}, {"seq": 7}, ["@anna"], None, "user")
    assert sent[0][1].startswith("Board post #7 on `release` [decision], addressed to you:\nship it")


def test_a_reader_that_cannot_be_told_is_named(monkeypatch):
    def gone(*a, **kw):
        raise router.LiveError("no such session")
    monkeypatch.setattr(router, "send", gone)
    told = board.announce({"topic": "release", "text": "x", "tags": [], "files": []}, {"seq": 7}, ["@anna"], None, "user")
    assert told == [{"to": "@anna", "error": "no such session"}]


def test_live_org_works_without_a_relay(monkeypatch):
    row = spawn.Spawned("lead", "claude", "/", "claude:l", "", 1.0, swarm="ab12cd")
    monkeypatch.setattr(spawn, "load_registry", lambda: {"lead": row})
    monkeypatch.setattr(spawn, "claim_addresses", lambda *args: None)
    monkeypatch.setattr(spawn_remote, "own_node", lambda: "")
    monkeypatch.setattr(spawn_remote, "look", lambda *args: spawn_remote.Look(running=True))
    monkeypatch.setattr(org, "_others", lambda: [])
    assert [agent["address"] for agent in org.rows()[0]] == ["claude:l"]
