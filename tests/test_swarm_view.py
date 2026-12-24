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
#     "numpy==2.5.4",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""`one-conv live swarm-view`: transcripts read back, the swarm put together from them, and its web server."""

import json
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime

import pytest
from click.testing import CliRunner

import one_conv_cli
from one_conv import archive, board
from one_conv.live import router, spawn, swarm, swarm_archive, swarm_control, swarm_history, swarm_usage, swarm_view, swarm_web, swarm_web_cli
from one_conv.live.model import LiveSession, envelope

SWARM = "ab12cd"
TOPIC = f"swarm-{SWARM}"


def uid(number: int) -> str:
    return f"{number:08x}-0000-4000-8000-000000000000"


INITIATOR, LEAD, MATE = f"claude:{uid(1)}", f"claude:{uid(2)}", f"codex:{uid(3)}"
HIRE, COPY, STRANGER = f"claude:{uid(4)}", f"codex:{uid(5)}", f"claude:{uid(6)}"
MEMBERS = [swarm.Member("claude", "opus"), swarm.Member("codex")]


def stamp(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat()


def sent(text: str, sender: str, message_id: str, title: str = "", reply: str = "expected") -> str:
    harness, _, ident = sender.partition(":")
    return envelope(text, LiveSession(harness, ident, title=title), message_id=message_id, reply=reply)


def claude_line(text: str, at: float) -> dict:
    return {"type": "user", "timestamp": stamp(at), "message": {"role": "user", "content": text}}


def codex_line(text: str, at: float) -> dict:
    return {"type": "response_item", "timestamp": stamp(at), "payload": {
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}


def omp_line(text: str, at: float) -> dict:
    return {"type": "message", "timestamp": stamp(at), "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("OMP_HOME", str(tmp_path / "omp"))
    return {"claude": tmp_path / "claude-config" / "projects" / "-w", "codex": tmp_path / "codex" / "sessions" / "d",
            "omp": tmp_path / "omp" / "agent" / "sessions" / "-w"}


@pytest.fixture
def write(homes):
    """Appends lines to an agent's transcript file and returns its path."""
    def append(address: str, *lines: dict):
        harness, _, ident = address.partition(":")
        path = homes[harness] / (f"{ident}.jsonl" if harness == "claude" else f"start-{ident}.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.writelines(json.dumps(line) + "\n" for line in lines)
        return path
    return append


@pytest.fixture
def team(write):
    """A lead and a codex started by the initiator, a hire of the lead's, and what they said."""
    brief = {n: swarm.brief(swarm.DEFAULT_PROMPT, "Ship the export", SWARM, n, MEMBERS, INITIATOR, "/w") for n in (1, 2)}
    roster = swarm.roster(SWARM, [(1, MEMBERS[0], LEAD), (2, MEMBERS[1], MATE)], 1)
    write(LEAD, claude_line(brief[1], 100), claude_line(sent(roster, INITIATOR, "r1", reply="none"), 110),
          {"type": "assistant", "timestamp": stamp(111), "message": {"model": "claude-opus-5-6", "content": [
              {"type": "text", "text": f"hired {HIRE}, and I see {STRANGER}"}]}},
          claude_line("Another Claude session sent a message:\n" + sent("done", HIRE, "m2", "Fixer"), 140))
    write(MATE, codex_line(brief[2], 101), codex_line(sent(roster, INITIATOR, "r1", reply="none"), 110),
          codex_line(sent("review `a.py`", LEAD, "m1", "The lead"), 120))
    write(COPY, codex_line(brief[2], 102), codex_line(sent(roster, INITIATOR, "r1", reply="none"), 110))
    write(HIRE, claude_line(spawn.with_reply_path("fix it", LiveSession(*LEAD.split(":"))), 130))
    write(STRANGER, claude_line("something a person typed", 90))
    write(INITIATOR, claude_line("start a swarm", 80), claude_line(sent("all green", LEAD, "m3"), 150),
          claude_line(sent("unrelated", STRANGER, "x1"), 151))


def no_turns(address):
    return None


@pytest.fixture
def world():
    history = swarm_history.History(no_turns)
    posts = [{"id": "p1", "seq": 1, "from": f"mac/{LEAD}", "name": "The lead", "text": "plan", "tags": ["plan"],
              "created": 115.0, "files": []},
             {"id": "p2", "seq": 2, "from": f"mac/{COPY}", "name": "", "text": "me too", "tags": [], "created": 116.0,
              "files": []}]
    return swarm_view.World(history, node="mac", topics={TOPIC: {"topic": TOPIC, "title": ""}}, posts={TOPIC: posts})


@pytest.fixture
def view(team, world):
    world.history.index()
    return swarm_view.build(SWARM, world)


def person(view: dict, address: str) -> dict:
    return next(row for row in view["people"] if row["address"] == address)


# --- briefs and rosters read back ---

def test_brief_reads_back_its_goal():
    text = swarm.brief(swarm.DEFAULT_PROMPT, "Ship\n\nthe export", SWARM, 2, MEMBERS, INITIATOR, "/w", lead=2)
    assert swarm.read_brief(text) == swarm.BriefFacts(SWARM, 2, "/w", INITIATOR, 2, {1: "claude opus", 2: "codex"},
                                                      "Ship\n\nthe export")


def test_brief_with_a_custom_prompt_reads_back_whole():
    text = swarm.brief("Rules.\n\n{goal}", "Ship", SWARM, 1, MEMBERS, None, "/w")
    assert swarm.read_brief(text).goal == "Rules.\n\nShip"


def test_brief_without_an_initiator_reports_to_the_person():
    assert swarm.read_brief(swarm.brief("p", "g", SWARM, 1, MEMBERS, None, "/w")).initiator == "user"


def test_other_text_is_no_brief():
    assert swarm.read_brief("Swarm of bees: you are member of nothing") is None


def test_roster_reads_back():
    text = swarm.roster(SWARM, [(1, MEMBERS[0], LEAD), (2, MEMBERS[1], MATE)], 2)
    assert swarm.read_roster(text) == (SWARM, {1: LEAD, 2: MATE}, 2)


def test_spawn_brief_reads_back_its_starter():
    assert spawn.started_by(spawn.with_reply_path("fix it", LiveSession("claude", "c1"))) == "claude:c1"


def test_typed_prompt_has_no_starter():
    assert spawn.started_by("fix it") == ""


# --- messages in a turn ---

def test_message_body_comes_back_as_sent():
    text = sent('see <one-conv-message from="x"> & <b>', LEAD, "m1", 'The "lead"')
    assert next(swarm_history.messages_in(text, MATE, 5.0)) == swarm_history.Message(
        "m1", LEAD, MATE, 5.0, 'see <one-conv-message from="x"> & <b>', 'The "lead"')


def test_two_messages_in_one_turn_both_count():
    turn = sent("one", LEAD, "m1") + "\n\n" + sent("two", LEAD, "m2")
    assert [message.text for message in swarm_history.messages_in(turn, MATE, 5.0)] == ["one", "two"]


def test_quoted_envelope_is_not_a_delivery():
    assert list(swarm_history.messages_in("Look at this: " + sent("one", LEAD, "m1"), MATE, 5.0)) == []


@pytest.mark.parametrize(("harness", "event"), [
    ("claude", {"type": "queue-operation", "operation": "enqueue", "content": "hi"}),
    ("claude", {"type": "attachment", "attachment": {"type": "queued_command", "prompt": "hi"}}),
    ("claude", claude_line("hi", 1)),
    ("codex", codex_line("hi", 1)),
    ("omp", {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]}}),
])
def test_user_turn_is_read_in_every_shape(harness, event):
    assert swarm_history.user_texts(harness, event) == ["hi"]


@pytest.mark.parametrize(("harness", "event"), [
    ("claude", {"type": "user", "message": {"content": [{"type": "tool_result", "content": "hi"}]}}),
    ("codex", {"type": "response_item", "payload": {"type": "function_call_output", "output": "hi"}}),
    ("omp", {"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}}),
])
def test_tool_output_and_answers_are_not_user_turns(harness, event):
    assert swarm_history.user_texts(harness, event) == []


# --- transcripts followed as they grow ---

@pytest.fixture
def history(homes):
    return swarm_history.History(no_turns)


def test_transcript_picks_up_appended_messages(history, write):
    write(LEAD, claude_line(sent("one", MATE, "m1"), 1))
    history.index()
    history.transcript(LEAD)
    write(LEAD, claude_line(sent("two", MATE, "m2"), 2))
    assert list(history.transcript(LEAD).messages) == ["m1", "m2"]


def test_half_written_line_waits_for_its_end(history, write):
    path = write(LEAD, claude_line(sent("one", MATE, "m1"), 1))
    line = json.dumps(claude_line(sent("two", MATE, "m2"), 2))
    path.write_text(path.read_text() + line[:40])
    history.index()
    history.transcript(LEAD)
    with path.open("a") as handle:
        handle.write(line[40:] + "\n")
    assert list(history.transcript(LEAD).messages) == ["m1", "m2"]


def test_rewritten_transcript_is_read_again(history, write):
    path = write(LEAD, claude_line(sent("one", MATE, "m1"), 1), claude_line(sent("two", MATE, "m2"), 2))
    history.index()
    history.transcript(LEAD)
    path.write_text(json.dumps(claude_line(sent("new", MATE, "m3"), 3)) + "\n")
    assert list(history.transcript(LEAD).messages) == ["m3"]


def test_message_recorded_twice_keeps_its_first_time(history, write):
    write(LEAD, claude_line(sent("one", MATE, "m1"), 1), claude_line(sent("one", MATE, "m1"), 9))
    history.index()
    assert history.transcript(LEAD).messages["m1"].at == 1


def test_side_model_is_not_the_agent_model(history, write):
    # Harnesses write their JSON without spaces, unlike json.dumps.
    write(MATE).write_text('{"model":"codex-auto-review"}\n{"model":"codex-auto-review"}\n{"model":"gpt-6.3-astra"}\n')
    history.index()
    assert history.transcript(MATE).model == "gpt-6.3-astra"


def test_cursor_turns_are_read_through_the_cli(homes):
    address = f"cursor:{uid(9)}"
    turns = [one_conv_cli.Turn(stamp(5), "user", [{"type": "text", "text": sent("hi", LEAD, "m1")}])]
    history = swarm_history.History({address: turns}.get)
    assert history.transcript(address).messages["m1"].text == "hi"


def test_fyi_notice_is_read_from_the_feed(homes):
    router._append_fyi(MATE, LEAD, sent("green", LEAD, "m1", reply="none"))
    assert [(notice.id, notice.text, notice.reply) for notice in swarm_history.History(no_turns).notices(MATE)] == [("m1", "green", "fyi")]


# --- the swarm put together ---

def test_stopped_members_and_hires_are_found_from_transcripts(view):
    assert {row["address"]: row["role"] for row in view["people"]} == {
        INITIATOR: "initiator", LEAD: "lead", MATE: "member", HIRE: "hire", COPY: "outside"}


def test_org_chart_parents(view):
    assert {row["address"]: row["parent"] for row in view["people"] if row["role"] != "outside"} == {
        INITIATOR: "", LEAD: INITIATOR, MATE: LEAD, HIRE: LEAD}


def test_messages_come_oldest_first_without_the_initiators_other_mail(view):
    assert [(m["from"], m["to"], m["text"]) for m in view["messages"] if not swarm.read_roster(m["text"])] == [
        (LEAD, MATE, "review `a.py`"), (HIRE, LEAD, "done"), (LEAD, INITIATOR, "all green")]


def test_board_authors_lose_this_machines_node_prefix(view):
    assert view["posts"][0]["from"] == LEAD


def test_untitled_swarm_is_named_after_its_goal(view):
    assert view["title"] == "Ship the export"


def test_stopped_agent_keeps_the_title_it_last_sent(view):
    assert person(view, HIRE)["title"] == "Fixer"


def test_member_is_named_by_its_label(view):
    assert person(view, MATE)["name"] == "codex"


def test_agent_without_a_process_has_ended(view):
    assert person(view, LEAD)["status"] == "ended"


@pytest.mark.parametrize(("reported", "shown"), [("waiting", "waiting"), ("busy", "busy"), ("loaded", "idle")])
def test_running_agent_status(team, world, reported, shown):
    world.history.index()
    world.live[LEAD] = LiveSession("claude", uid(2), status=reported)
    assert person(swarm_view.build(SWARM, world), LEAD)["status"] == shown


def test_hire_is_named_by_its_tmux_session(team, world):
    world.history.index()
    world.registry["swarm-s-fixes"] = spawn.Spawned("swarm-s-fixes", "claude", "/w", HIRE, LEAD, 130.0)
    assert person(swarm_view.build(SWARM, world), HIRE)["name"] == "s-fixes"


def test_hire_on_another_machine_is_named_by_its_session_there(team, world):
    world.history.index()
    world.registry["box-1:s-fixes"] = spawn.Spawned("box-1:s-fixes", "claude", "/w", HIRE, LEAD, 130.0)
    assert person(swarm_view.build(SWARM, world), HIRE)["name"] == "s-fixes"


def test_hire_on_another_machine_under_the_default_session_name_has_no_nickname(team, world):
    world.history.index()
    world.registry["box-1:claude-w-1a2b"] = spawn.Spawned("box-1:claude-w-1a2b", "claude", "/w", HIRE, LEAD, 130.0)
    assert person(swarm_view.build(SWARM, world), HIRE)["name"] == ""


def test_a_swarm_whose_members_all_run_elsewhere_is_listed():
    world = swarm_view.World(swarm_history.History(no_turns), registry={
        "box-1:swarm-ab12cd-1-claude": spawn.Spawned("box-1:swarm-ab12cd-1-claude", "claude", "/w", "box-1/claude:a",
                                                     swarm="ab12cd")})
    assert swarm_view.swarm_ids(world) == ["ab12cd"]


def test_note_to_the_person_is_a_message_to_you(team, world):
    world.history.index()
    world.notes = [{"id": "n1", "from": f"mac/{LEAD}", "text": "need a login", "created": 160.0}]
    assert swarm_view.build(SWARM, world)["messages"][-1]["to"] == "user"


def test_swarm_started_by_a_member_is_linked_not_merged(team, world, write):
    inner = f"claude:{uid(7)}"
    write(inner, claude_line(swarm.brief("p", "g", "ffffff", 1, MEMBERS[:1], LEAD, "/w"), 135))
    write(LEAD, {"type": "assistant", "message": {"content": [{"type": "text", "text": inner}]}})
    world.history.index()
    assert swarm_view.build(SWARM, world)["subswarms"] == ["ffffff"]


# Addresses are read in alphabetical order, so these come before and after everybody else's.
FIRST_OR_LAST = pytest.mark.parametrize("newcomer", [f"claude:{uid(0)}", f"omp:{uid(99)}"], ids=["first", "last"])


@FIRST_OR_LAST
def test_swarm_started_by_a_hire_is_linked_in_any_reading_order(team, world, write, newcomer):
    write(newcomer, claude_line(swarm.brief("p", "g", "ffffff", 1, MEMBERS[:1], HIRE, "/w"), 135)
          if newcomer.startswith("claude") else omp_line(swarm.brief("p", "g", "ffffff", 1, MEMBERS[:1], HIRE, "/w"), 135))
    for address in (LEAD, HIRE):
        write(address, {"type": "assistant", "message": {"content": [{"type": "text", "text": newcomer}]}})
    world.history.index()
    assert swarm_view.build(SWARM, world)["subswarms"] == ["ffffff"]


@FIRST_OR_LAST
def test_agent_the_initiator_adds_joins_in_any_reading_order(team, world, write, newcomer):
    brief = spawn.with_reply_path("help", LiveSession(*INITIATOR.split(":")))
    write(newcomer, claude_line(brief, 150) if newcomer.startswith("claude") else omp_line(brief, 150))
    world.posts[TOPIC].append({"id": "p3", "seq": 3, "from": f"mac/{newcomer}", "text": "hi", "created": 151.0})
    world.history.index()
    assert person(swarm_view.build(SWARM, world), newcomer)["role"] == "hire"


def test_swarm_known_only_by_its_registry_is_listed():
    world = swarm_view.World(swarm_history.History(no_turns), registry={
        f"swarm-{SWARM}-1-claude": spawn.Spawned(f"swarm-{SWARM}-1-claude", "claude", "/w")})
    assert swarm_view.swarm_ids(world) == [SWARM]


def test_other_topics_are_not_swarms():
    world = swarm_view.World(swarm_history.History(no_turns), topics={"release-2-0": {}, "swarm-notes": {}})
    assert swarm_view.swarm_ids(world) == []


def test_summary_counts_the_team_only(view):
    assert swarm_view.summary(view)["members"] == 3

# --- tokens ---

def call(ident: str, model: str = "opus", **usage) -> bytes:
    return json.dumps({"type": "assistant", "message": {"id": ident, "role": "assistant", "model": model, "usage": usage}},
                      separators=(",", ":")).encode()


def codex_total(tokens_in: int, cached: int, out: int) -> bytes:
    usage = {"input_tokens": tokens_in, "cached_input_tokens": cached, "output_tokens": out}
    return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": usage}}},
                      separators=(",", ":")).encode()


def spent(harness: str, *lines: bytes) -> dict:
    usage = swarm_usage.Usage(harness)
    usage.feed(lines)
    return swarm_usage.merged([usage])


def test_claude_call_written_on_several_lines_counts_once():
    assert spent("claude", call("a", input_tokens=2, output_tokens=1), call("a", input_tokens=2, output_tokens=9)) == {
        "opus": {"input": 2, "cached": 0, "output": 9}}


def test_claude_cache_writes_are_new_input():
    assert spent("claude", call("a", input_tokens=2, cache_creation_input_tokens=5, cache_read_input_tokens=70)) == {
        "opus": {"input": 7, "cached": 70, "output": 0}}


def test_codex_running_totals_are_not_added_up():
    turn = b'{"type":"turn_context","payload":{"model":"gpt"}}'
    assert spent("codex", turn, codex_total(10, 4, 1), codex_total(30, 20, 3), codex_total(30, 20, 3)) == {
        "gpt": {"input": 10, "cached": 20, "output": 3}}


def test_codex_total_that_starts_over_keeps_what_came_before():
    assert spent("codex", codex_total(30, 0, 3), codex_total(5, 0, 1))[""]["input"] == 35


def test_omp_usage_is_read():
    assert spent("omp", call("a", input=3, cacheRead=4, cacheWrite=5, output=6)) == {
        "opus": {"input": 8, "cached": 4, "output": 6}}


def test_harness_without_counts_reports_none():
    assert spent("cursor", call("a", input_tokens=2)) == {}


def test_subagent_tokens_belong_to_their_agent(history, write):
    path = write(LEAD, claude_line("hi", 1))
    side = path.with_suffix("") / "subagents" / "agent-1.jsonl"
    side.parent.mkdir(parents=True)
    side.write_bytes(call("s", "haiku", output_tokens=4) + b"\n")
    history.index()
    assert history.transcript(LEAD).tokens == {"haiku": {"input": 0, "cached": 0, "output": 4}}


def test_swarm_tokens_add_up_its_team(team, world, write):
    for address in (LEAD, HIRE, STRANGER, INITIATOR):
        write(address).open("ab").write(call(address, output_tokens=5) + b"\n")
    world.history.index()
    assert swarm_view.build(SWARM, world)["tokens"] == {"opus": {"input": 0, "cached": 0, "output": 10}}


def test_nested_swarms_are_listed_once_however_deep():
    views = {name: {"id": name, "title": name, "tokens": {}, "subswarms": below}
             for name, below in {"a": ["b"], "b": ["c", "a"], "c": []}.items()}
    swarm_view.nest(views)
    assert [row["id"] for row in views["a"]["nested"]] == ["b", "c"]


# --- members on other machines, read from the archive ---

class StubArchive:
    """The archive's three reads, over captures packed as the sync packs them."""

    def __init__(self):
        self.rows, self.manifests, self.chunks, self.read = {}, {}, {}, []

    def store(self, origin: str, address: str, content: bytes, sides: dict | None = None, turns: list | None = None,
              name: str = "", mtime: float = 1.0):
        harness, _, ident = address.partition(":")
        name = name or f"{ident}.jsonl"
        capture = {"origin": origin, "turns": turns or [], "turns_with_subagents": [], "search_text": [],
                   "originals": {f"/home/u/{name}": content, **(sides or {})}}
        manifest, chunks = archive.pack(capture)
        self.chunks |= chunks
        key = f"{origin}-{name}"
        summary = {"uuid": ident, "source": harness, "cwd": "/w", "start": "", "end": "", "title": "", "turns": 1, "tokens": 0}
        self.manifests[key] = manifest
        self.rows[key] = {"key": key, "revision": archive.revision(manifest), "origin": origin, "source": harness, "cwd": "/w",
                          "session": ident, "locator": name, "mtime": mtime, "unread_native": None, "account_label": None,
                          "summary": summary}

    def request(self, path: str) -> dict:
        return {"items": list(self.rows.values()), "next": None, "sequence": 0, "generation": "g"}

    def read_conversation(self, key: str) -> dict:
        return self.manifests[key]

    def read_chunks(self, names: list[str]) -> bytes:
        self.read += names
        return b"".join(self.chunks[name] for name in names)

    def read_field(self, manifest: dict, name: str):
        return json.loads(self.read_chunks(manifest["fields"][name]))


@pytest.fixture
def remote():
    return StubArchive()


@pytest.fixture
def fleet(remote):
    found = swarm_archive.Archive(lambda: remote)
    found.node = "mac"
    return found


def settle(fleet, ask):
    """What `ask` returns once every download it caused has arrived."""
    fleet.list_changes()
    ask()
    while fleet.pending:
        time.sleep(0.005)
        fleet.refresh()
    return ask()


def jsonl(*lines: dict) -> bytes:
    return b"".join(json.dumps(line).encode() + b"\n" for line in lines)


def test_message_received_on_another_machine_is_read(fleet, remote):
    remote.store("box", LEAD, jsonl(claude_line(sent("hi", MATE, "m1"), 1)))
    message = settle(fleet, lambda: fleet.transcript(f"box/{LEAD}")).messages["m1"]
    assert (message.sender, message.receiver, message.text) == (f"box/{MATE}", f"box/{LEAD}", "hi")


def test_sender_on_a_third_machine_keeps_its_node(fleet, remote):
    remote.store("box", LEAD, jsonl(claude_line(sent("hi", MATE, "m1").replace(MATE, f"far/{MATE}"), 1)))
    assert settle(fleet, lambda: fleet.transcript(f"box/{LEAD}")).messages["m1"].sender == f"far/{MATE}"


def test_growing_archived_transcript_costs_only_its_new_chunks(fleet, remote):
    first = jsonl(claude_line("x" * archive.CHUNK_BYTES, 1), claude_line(sent("one", MATE, "m1"), 2))
    remote.store("box", LEAD, first)
    settle(fleet, lambda: fleet.transcript(f"box/{LEAD}"))
    remote.read.clear()
    remote.store("box", LEAD, first + jsonl(claude_line(sent("two", MATE, "m2"), 3)))
    found = settle(fleet, lambda: fleet.transcript(f"box/{LEAD}"))
    assert (list(found.messages), len(remote.read)) == (["m1", "m2"], 1)


def big(count: int) -> bytes:
    """Messages `m0`... each in a line of one and a half chunks."""
    return jsonl(*(claude_line(sent("x" * (archive.CHUNK_BYTES * 3 // 2), MATE, f"m{n}"), n + 1) for n in range(count)))


def test_long_archived_transcript_is_read_whole_in_parts(fleet, remote, monkeypatch):
    monkeypatch.setattr(swarm_archive, "PART_CHUNKS", 2)
    remote.store("box", LEAD, big(5))

    def ask():
        return fleet.transcript(f"box/{LEAD}")
    settle(fleet, ask)
    while fleet.pending:
        settle(fleet, ask)
    assert list(ask().messages) == [f"m{n}" for n in range(5)]


def test_transcript_read_in_part_is_still_arriving(fleet, remote, monkeypatch):
    monkeypatch.setattr(swarm_archive, "PART_CHUNKS", 2)
    remote.store("box", LEAD, big(5))
    settle(fleet, lambda: fleet.transcript(f"box/{LEAD}"))
    assert fleet.arriving == 1


def test_line_longer_than_a_part_is_read(fleet, remote, monkeypatch):
    monkeypatch.setattr(swarm_archive, "PART_CHUNKS", 1)
    remote.store("box", LEAD, big(1))
    assert "m0" in settle(fleet, lambda: fleet.transcript(f"box/{LEAD}")).messages


def test_rewritten_archived_transcript_is_read_again(fleet, remote):
    remote.store("box", LEAD, jsonl(claude_line("x" * archive.CHUNK_BYTES, 1), claude_line(sent("one", MATE, "m1"), 2)))
    settle(fleet, lambda: fleet.transcript(f"box/{LEAD}"))
    remote.store("box", LEAD, jsonl(claude_line(sent("new", MATE, "m3"), 3)))
    assert list(settle(fleet, lambda: fleet.transcript(f"box/{LEAD}")).messages) == ["m3"]


def test_archived_subagents_are_counted(fleet, remote):
    remote.store("box", LEAD, jsonl(claude_line("hi", 1)),
                 {"/home/u/s/subagents/agent-1.jsonl": call("s", "haiku", output_tokens=4) + b"\n"})
    assert settle(fleet, lambda: fleet.transcript(f"box/{LEAD}")).tokens["haiku"]["output"] == 4


def test_archived_cursor_session_is_read_from_its_turns(fleet, remote):
    address = f"cursor:{uid(9)}"
    remote.store("box", address, b"", turns=[
        {"ts": stamp(5), "role": "user", "blocks": [{"type": "text", "text": sent("hi", LEAD, "m1")}]}])
    assert settle(fleet, lambda: fleet.transcript(f"box/{address}")).messages["m1"].text == "hi"


def test_archived_brief_names_its_starter_with_its_node(fleet, remote):
    remote.store("box", HIRE, jsonl(claude_line(spawn.with_reply_path("fix", LiveSession(*LEAD.split(":"))), 1)))
    assert settle(fleet, lambda: fleet.brief(f"box/{HIRE}")).by == f"box/{LEAD}"


def test_transcript_that_only_grew_is_not_arriving(fleet, remote):
    remote.store("box", LEAD, jsonl(claude_line("a", 1)))
    settle(fleet, lambda: fleet.transcript(f"box/{LEAD}"))
    remote.store("box", LEAD, jsonl(claude_line("a", 1), claude_line("b", 2)))
    fleet.list_changes()
    fleet.transcript(f"box/{LEAD}")
    assert (fleet.pending, fleet.arriving) == (1, 0)


def test_brief_on_its_way_is_arriving(fleet, remote):
    remote.store("box", LEAD, jsonl(claude_line("a", 1)))
    fleet.list_changes()
    fleet.brief(f"box/{LEAD}")
    assert fleet.arriving == 1


def test_session_that_is_no_brief_stops_arriving(fleet, remote):
    remote.store("box", LEAD, jsonl(claude_line("a", 1)))
    settle(fleet, lambda: fleet.brief(f"box/{LEAD}"))
    remote.store("box", LEAD, jsonl(claude_line("a", 1), claude_line("b", 2)))
    fleet.list_changes()
    fleet.brief(f"box/{LEAD}")
    assert (fleet.pending, fleet.arriving) == (1, 0)


def test_codex_subagent_does_not_replace_its_parent(fleet, remote):
    remote.store("box", MATE, jsonl(codex_line(sent("hi", LEAD, "m1"), 1)))
    # Its file carries the parent's session id and is the newest.
    remote.store("box", MATE, jsonl(codex_line("side work", 2)), name=f"rollout-{HIRE.partition(':')[2]}.jsonl", mtime=9.0)
    assert list(settle(fleet, lambda: fleet.transcript(f"box/{MATE}")).messages) == ["m1"]


@pytest.mark.parametrize("address", [LEAD, f"cursor:{uid(9)}"])
def test_fyi_notice_left_on_another_machine_is_read(homes, fleet, remote, address):
    row = {"id": "n1", "at": 5.0, "from": MATE, "to": address, "text": sent("fyi", MATE, "m9", reply="none")}
    remote.store("box", address, b"", {swarm_archive.INBOX: jsonl(row)})
    settle(fleet, lambda: fleet.transcript(f"box/{address}"))
    message = swarm_history.History(no_turns, fleet).notices(f"box/{address}")[0]
    assert (message.id, message.sender, message.text, message.reply) == ("m9", f"box/{MATE}", "fyi", "fyi")


def test_failed_download_is_asked_again(fleet, remote, monkeypatch):
    remote.store("box", LEAD, jsonl(claude_line(sent("hi", MATE, "m1"), 1)))
    read = remote.read_chunks

    def fail(names):
        raise archive.ArchiveError("relay down")
    monkeypatch.setattr(remote, "read_chunks", fail)
    settle(fleet, lambda: fleet.transcript(f"box/{LEAD}", fetch=not fleet.pending))
    monkeypatch.setattr(remote, "read_chunks", read)
    assert "m1" in settle(fleet, lambda: fleet.transcript(f"box/{LEAD}")).messages


def test_silent_relay_keeps_what_was_listed(fleet, remote, monkeypatch):
    remote.store("box", LEAD, b"")
    fleet.list_changes()

    def fail(path):
        raise archive.ArchiveError("relay down")
    monkeypatch.setattr(remote, "request", fail)
    fleet.list_changes()
    assert (fleet.error, fleet.knows(f"box/{LEAD}")) == ("relay down", True)


@pytest.mark.parametrize(("origins", "expected"), [(["box", "mac"], LEAD), (["far", "box"], f"box/{LEAD}")])
def test_session_two_machines_hold_has_one_address(fleet, remote, origins, expected):
    for origin in origins:
        remote.store(origin, LEAD, b"")
    fleet.list_changes()
    assert fleet.address(LEAD) == expected


@pytest.fixture
def spread(fleet, remote, write):
    """A swarm the box started: its lead and a hire there, its codex on this machine."""
    members = [swarm.Member("claude", "opus"), swarm.Member("codex", node="mac")]
    brief = [swarm.brief(swarm.DEFAULT_PROMPT, "Ship", SWARM, n, members, by, "/w", home="box")
             for n, by in ((1, INITIATOR), (2, f"box/{INITIATOR}"))]
    roster = swarm.roster(SWARM, [(1, members[0], f"box/{LEAD}"), (2, members[1], f"mac/{MATE}")], 1)
    remote.store("box", LEAD, jsonl(claude_line(brief[0], 100), claude_line(sent(roster, INITIATOR, "r1"), 110),
                                    claude_line(sent("ready", MATE, "m1").replace(MATE, f"mac/{MATE}"), 120),
                                    claude_line(f"hired {HIRE}", 125)))
    remote.store("box", HIRE, jsonl(claude_line(spawn.with_reply_path("fix", LiveSession(*LEAD.split(":"))), 130)))
    write(MATE, codex_line(brief[1], 101), codex_line(sent("go", LEAD, "m2").replace(LEAD, f"box/{LEAD}"), 140))
    world = swarm_view.World(swarm_history.History(no_turns, fleet), node="mac", topics={TOPIC: {"topic": TOPIC}},
                             posts={TOPIC: [{"id": "p1", "seq": 1, "from": f"box/{LEAD}", "text": "plan", "created": 115.0}]})
    world.history.index()

    def ask():
        fleet.refresh()
        return swarm_view.build(SWARM, world)
    fleet.list_changes()
    view = ask()
    while fleet.pending:
        time.sleep(0.005)
        view = ask()
    return view, world


def test_swarm_over_two_machines_is_whole(spread):
    assert {row["address"]: row["role"] for row in spread[0]["people"]} == {
        f"box/{INITIATOR}": "initiator", f"box/{LEAD}": "lead", MATE: "member", f"box/{HIRE}": "hire"}


def test_messages_cross_machines_both_ways(spread):
    assert {(m["from"], m["to"]) for m in spread[0]["messages"] if not swarm.read_roster(m["text"])} == {
        (MATE, f"box/{LEAD}"), (f"box/{LEAD}", MATE)}


def test_person_names_their_machine(spread):
    assert [person(spread[0], address)["node"] for address in (MATE, f"box/{LEAD}")] == ["mac", "box"]


@pytest.mark.parametrize(("online", "shown"), [([f"box/{STRANGER}"], "ended"), ([], "unknown")])
def test_only_an_answering_machine_tells_that_an_agent_ended(spread, online, shown):
    view, world = spread
    world.remote = {address: {} for address in online}
    assert person(swarm_view.build(SWARM, world), f"box/{LEAD}")["status"] == shown


def test_swarm_running_elsewhere_without_a_post_is_listed(spread):
    world = spread[1]
    world.topics, world.remote = {}, {f"box/{LEAD}": {}}
    assert swarm_view.swarm_ids(world) == [SWARM]


# --- the board, read whole ---

def test_read_all_pages_through_a_long_topic(monkeypatch):
    monkeypatch.setattr(board, "PAGE", 2)
    monkeypatch.setattr(board, "_page", lambda topic, after, tags, limit: {
        "posts": [{"seq": seq} for seq in range(1, 6) if seq > after][:limit]})
    assert [post["seq"] for post in board.read_all(TOPIC)] == [1, 2, 3, 4, 5]


# --- the server ---

@pytest.fixture
def server(team, monkeypatch):
    """The real server over the team's transcripts, with the relay and the process list stubbed."""
    monkeypatch.setattr(router, "list_all", lambda: [LiveSession("claude", uid(2), title="Lead now", status="busy")])
    monkeypatch.setattr(router, "remote_sessions", list)
    monkeypatch.setattr(router, "node_name", lambda: "mac")
    monkeypatch.setattr(router, "latest_notes", lambda limit: {"messages": []})
    monkeypatch.setattr(board, "topics", lambda reader: [
        {"topic": TOPIC, "title": "Export", "posts": 1, "last": 1, "last_post": 115.0}])
    monkeypatch.setattr(board, "read_all", lambda topic: [
        {"id": "p1", "seq": 1, "from": f"mac/{LEAD}", "name": "", "text": "plan", "tags": [], "created": 115.0, "files": []}])
    monkeypatch.setattr(board, "get_file", lambda topic, file_id: ({"name": "é x.html"}, b"<script>"))
    snapshots = swarm_web.Snapshots(swarm_web.Source(no_turns, swarm_archive.Archive(lambda: None)))
    snapshots.start()
    http = swarm_web.make_server(snapshots, 0)
    threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    yield f"http://127.0.0.1:{http.server_address[1]}"
    http.shutdown()
    http.server_close()


def get(url: str, **headers):
    try:
        return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30)
    except urllib.error.HTTPError as error:
        return error


def test_server_lists_the_swarms(server):
    rows = json.load(get(f"{server}/api/swarms"))["swarms"]
    assert [(row["id"], row["title"], row["busy"]) for row in rows] == [(SWARM, "Export", 1)]


@pytest.mark.parametrize("path", ["/api/swarms", f"/api/swarms/{SWARM}"])
def test_server_says_what_has_not_arrived(server, monkeypatch, path):
    monkeypatch.setattr(swarm_archive.Archive, "arriving", 3)
    assert json.load(get(server + path))["loading"] == 3


def test_server_gives_one_swarm(server):
    assert person(json.load(get(f"{server}/api/swarms/{SWARM}")), LEAD)["title"] == "Lead now"


def test_unchanged_swarm_is_not_sent_again(server):
    tag = get(f"{server}/api/swarms/{SWARM}").headers["ETag"]
    assert get(f"{server}/api/swarms/{SWARM}", **{"If-None-Match": tag}).status == 304


def test_unknown_swarm_is_not_found(server):
    assert get(f"{server}/api/swarms/000000").status == 404


@pytest.mark.parametrize("path", ["/", "/api/swarms", f"/files/{TOPIC}/{'0' * 32}"])
def test_foreign_host_is_refused(server, path):
    assert get(server + path, Host="evil.example").status == 403


@pytest.fixture
def acted(server, monkeypatch):
    """Sends a POST to the server and keeps what it asked of swarm_control."""
    asked = []
    monkeypatch.setattr(swarm_control, "act", lambda kind, swarm_id: asked.append((kind, swarm_id)) or swarm_control.Outcome(
        [{"was_running": True}, {"was_running": False}], {("box-1", swarm_id): "no answer"}))

    def post(path, **headers):
        request = urllib.request.Request(server + path, method="POST", headers={"Origin": server, **headers})
        try:
            return urllib.request.urlopen(request, timeout=30)
        except urllib.error.HTTPError as error:
            return error
    post.asked = asked
    return post


@pytest.mark.parametrize(("action", "kind"), [("pause", "agent-pause"), ("resume", "agent-resume"), ("stop", "agent-stop")])
def test_page_acts_on_a_whole_swarm(acted, action, kind):
    acted(f"/api/swarms/{SWARM}/{action}")
    assert acted.asked == [(kind, SWARM)]


def test_page_is_told_what_was_done_and_what_was_not(acted):
    assert json.load(acted(f"/api/swarms/{SWARM}/pause")) == {"agents": 1, "failed": ["box-1: no answer"]}


@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Origin": "null"}, {"Host": "evil.example"}],
                         ids=["other-site", "sandboxed", "rebound-name"])
def test_another_website_cannot_act_on_a_swarm(acted, headers):
    acted(f"/api/swarms/{SWARM}/stop", **headers)
    assert acted.asked == []


def test_a_request_without_an_origin_is_refused(server):
    request = urllib.request.Request(f"{server}/api/swarms/{SWARM}/stop", method="POST")
    with pytest.raises(urllib.error.HTTPError, match="403"):
        urllib.request.urlopen(request, timeout=30)


def test_page_runs_only_its_own_script(server):
    policy = get(f"{server}/").headers["Content-Security-Policy"]
    assert "script-src 'sha256-" in policy and "script-src 'unsafe-inline'" not in policy


def test_board_file_is_always_a_download(server):
    answer = get(f"{server}/files/{TOPIC}/{'0' * 32}")
    assert answer.headers["Content-Disposition"] == "attachment; filename*=UTF-8''%C3%A9%20x.html"


def test_board_outage_keeps_the_last_posts(server, monkeypatch):
    source = swarm_web.Source(no_turns)
    source._refresh_board()

    def fail(reader):
        raise board.BoardError("relay down")
    monkeypatch.setattr(board, "topics", fail)
    source._refresh_board()
    assert (source.board_error, len(source.world.posts[TOPIC])) == ("relay down", 1)


# --- the command ---

@pytest.fixture
def served(monkeypatch):
    """Runs the command with a server that stops at once, and records the addresses it opens."""
    opened = []
    monkeypatch.setattr(swarm_web_cli.webbrowser, "open", opened.append)
    monkeypatch.setattr(swarm_web.ThreadingHTTPServer, "serve_forever", lambda self: None)
    return opened


def test_command_opens_the_chosen_swarm(served):
    CliRunner().invoke(one_conv_cli.cli, ["live", "swarm-view", SWARM, "--port", "0"])
    assert served[0].endswith(f"/#{SWARM}")


def test_command_leaves_the_browser_alone_with_no_open(served):
    CliRunner().invoke(one_conv_cli.cli, ["live", "swarm-view", "--no-open", "--port", "0"])
    assert served == []


def test_chosen_port_that_is_taken_is_an_error(served):
    with swarm_web.make_server(None, 0) as busy:
        result = CliRunner().invoke(one_conv_cli.cli, ["live", "swarm-view", "--port", str(busy.server_address[1])])
    assert "is taken" in result.output


def test_default_port_that_is_taken_falls_back(served, monkeypatch):
    with swarm_web.make_server(None, 0) as busy:
        monkeypatch.setattr(swarm_web_cli, "DEFAULT_PORT", busy.server_address[1])
        result = CliRunner().invoke(one_conv_cli.cli, ["live", "swarm-view"])
    assert result.exit_code == 0


# --- the command with --json ---

@pytest.fixture
def printed(homes, remote, monkeypatch):
    """Runs `swarm-view --json` on a machine that holds none of the swarm: its lead ran on `box`."""
    brief = swarm.brief(swarm.DEFAULT_PROMPT, "Ship", SWARM, 1, [swarm.Member("claude")], INITIATOR, "/w")
    remote.store("box", LEAD, jsonl(claude_line(brief, 100), claude_line(sent("done", HIRE, "m1"), 120)))
    remote.store("box", HIRE, jsonl(claude_line(spawn.with_reply_path("fix", LiveSession(*LEAD.split(":"))), 110)))
    # The default was bound when the module loaded.
    monkeypatch.setattr(swarm_archive.Archive.__init__, "__defaults__", (lambda: remote,))
    monkeypatch.setattr(router, "list_all", list)
    monkeypatch.setattr(router, "remote_sessions", list)
    monkeypatch.setattr(router, "node_name", lambda: "mac")
    monkeypatch.setattr(router, "latest_notes", lambda limit: {"messages": []})
    monkeypatch.setattr(board, "topics", lambda reader: [
        {"topic": TOPIC, "title": "Export", "posts": 1, "last": 1, "last_post": 115.0}])
    monkeypatch.setattr(board, "read_all", lambda topic: [
        {"id": "p1", "seq": 1, "from": f"box/{LEAD}", "name": "", "text": "plan", "tags": [], "created": 115.0, "files": []}])
    monkeypatch.setattr(swarm_web, "ARRIVAL_SECONDS", 0.01)
    return lambda *args: CliRunner().invoke(one_conv_cli.cli, ["live", "swarm-view", *args, "--json"])


def test_json_waits_for_a_swarm_that_ran_elsewhere(printed):
    found = json.loads(printed(SWARM).stdout)
    assert ([person["address"] for person in found["people"] if person["role"] == "hire"], len(found["messages"]),
            found["loading"]) == ([f"box/{HIRE}"], 1, 0)


def test_json_without_an_id_lists_the_swarms(printed):
    assert [(row["id"], row["members"], row["messages"]) for row in json.loads(printed().stdout)["swarms"]] == [(SWARM, 2, 1)]


def test_json_of_an_unknown_swarm_fails(printed):
    assert "There is no swarm 000000." in printed("000000").output


def test_json_asks_a_silent_board_again(printed, monkeypatch):
    topics, answers = board.topics, [board.BoardError("relay down")]

    def flaky(reader):
        if answers:
            raise answers.pop()
        return topics(reader)
    monkeypatch.setattr(board, "topics", flaky)
    found = json.loads(printed(SWARM).stdout)
    assert (len(found["posts"]), found["board_error"]) == (1, "")


@pytest.mark.parametrize(("why", "code"), [(board.NO_RELAY, 0), ("relay down", 1)], ids=["no-relay", "silent-relay"])
def test_json_fails_only_for_a_board_it_misses(printed, remote, monkeypatch, why, code):
    def fail(reader):
        raise board.BoardError(why)
    monkeypatch.setattr(board, "topics", fail)
    monkeypatch.setattr(router, "remote_sessions", lambda: [{"address": f"box/{LEAD}"}])
    monkeypatch.setattr(swarm_web, "STALL_SECONDS", 0.1)
    assert printed(SWARM).exit_code == code


@pytest.fixture
def unread(printed, remote, monkeypatch):
    """The same command when the transcripts never arrive in time."""
    def fail(key):
        raise archive.ArchiveError("relay down")
    monkeypatch.setattr(remote, "read_conversation", fail)
    monkeypatch.setattr(swarm_web, "STALL_SECONDS", 0.05)
    return printed(SWARM)


def test_json_that_lacks_a_transcript_fails(unread):
    assert unread.exit_code == 1


def test_json_that_lacks_a_transcript_still_prints_the_rest(unread):
    assert json.loads(unread.stdout)["loading"] == 1
