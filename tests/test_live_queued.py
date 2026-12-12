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
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""Messages to a Claude Code session that is not running: queued here or through the relay, delivered once it runs."""

import json
import sqlite3
import time
import uuid
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from one_conv.live import bridge, claude, held, hubclient, names, router
from one_conv.live.cli import build_live_group
from one_conv.live.model import LiveSession
from test_live_bridge import hub  # noqa: F401 -- the loopback relay fixture

STOPPED_ID = "0b5e7a1c-2d3f-4a5b-8c9d-0e1f2a3b4c5d"
TARGET = f"claude:{STOPPED_ID}"
SENDER = LiveSession("omp", "lead-1", "/lead", "lead")


def write_transcript(session_id=STOPPED_ID, cwd="/work"):
    """A transcript as Claude Code leaves it under the conftest's CLAUDE_CONFIG_DIR."""
    folder = claude.claude_home() / "projects" / "-work"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session_id}.jsonl"
    path.write_text(json.dumps({"type": "user", "cwd": cwd, "sessionId": session_id}) + "\n")
    return path


@pytest.fixture
def agent(monkeypatch):
    """A Claude session with a transcript and no process; set `running`/`status` to start it."""
    transcript = write_transcript()
    state = SimpleNamespace(running=False, status="idle", delivery="socket", received=[], bridge=True,
                            transcript=transcript)

    def listing(harness=None):
        session = LiveSession("claude", STOPPED_ID, "/work", "", state.status, 4242, state.delivery)
        return [session] if state.running and harness in (None, "claude") else []
    monkeypatch.setattr(router, "list_all", listing)
    monkeypatch.setitem(router.ADAPTERS, "claude", SimpleNamespace(
        deliver=lambda session, text: state.received.append(text) or "delivered"))
    monkeypatch.setattr(held, "bridge_running", lambda: state.bridge)
    return state


def due(now=None):
    return held.deliver_due(router.list_all, router.ADAPTERS, now=now)


def test_a_session_with_only_a_transcript_resolves_as_not_running(agent):
    assert router.resolve(TARGET).status == claude.NOT_RUNNING


def test_a_session_without_a_transcript_is_still_refused(agent):
    with pytest.raises(router.LiveError, match="No live session"):
        router.resolve("claude:ffffffff-0000-0000-0000-000000000000")


def test_a_send_to_a_session_that_is_not_running_is_queued(agent):
    receipt = router.send(TARGET, "when you are back", SENDER)
    assert receipt["status"] == f"queued until {TARGET} runs again"


def test_a_queued_message_is_not_delivered_while_the_session_is_not_running(agent):
    router.send(TARGET, "when you are back", SENDER)
    due()
    assert agent.received == []


def test_a_queued_message_stays_held_past_the_gone_delay(agent):
    receipt = router.send(TARGET, "when you are back", SENDER)
    due(now=time.time() + held.GONE_SECONDS + 1)
    assert held.lookup(receipt["id"])["status"] == "held"


def test_a_name_held_by_a_session_that_is_not_running_still_reaches_it(agent):
    names.set_name("dormant", TARGET, is_live=lambda address: False)
    receipt = router.send("@dormant", "when you are back", SENDER)
    assert receipt["status"] == f"queued until {TARGET} runs again"


def test_another_session_can_take_the_name_of_one_that_is_not_running(agent):
    names.set_name("dormant", TARGET, is_live=lambda address: False)
    names.set_name("dormant", "omp:other", is_live=lambda address: False, replace=True)
    assert names.address_for("dormant") == "omp:other"


def test_a_queued_message_is_delivered_once_the_session_runs(agent):
    router.send(TARGET, "when you are back", SENDER)
    agent.running = True
    due()
    assert len(agent.received) == 1


def test_a_queued_message_is_delivered_at_most_once(agent):
    router.send(TARGET, "when you are back", SENDER)
    agent.running = True
    due()
    due()
    assert len(agent.received) == 1


def test_a_queued_message_goes_to_a_busy_session_that_runs_again(agent):
    router.send(TARGET, "when you are back", SENDER)
    agent.running, agent.status = True, "busy"
    due()
    assert len(agent.received) == 1


def test_a_queued_idle_message_waits_for_the_resumed_turn_to_end(agent):
    router.send(TARGET, "after your turn", SENDER, when="idle")
    agent.running, agent.status = True, "busy"
    due()
    assert agent.received == []


def test_a_session_still_opening_its_inbox_keeps_its_queued_message(agent):
    router.send(TARGET, "when you are back", SENDER)
    agent.running, agent.delivery = True, "none"
    due()
    assert agent.received == []


def test_queued_messages_are_delivered_oldest_first(agent):
    router.send(TARGET, "first", SENDER)
    router.send(TARGET, "second", SENDER)
    agent.running = True
    due()
    assert ["first" in text for text in agent.received] == [True, False]


def test_a_queued_message_keeps_its_sender_envelope(agent):
    router.send(TARGET, "when you are back", SENDER)
    agent.running = True
    due()
    assert 'from="omp:lead-1"' in agent.received[0]


def test_a_delivered_queued_message_is_recorded_delivered(agent):
    receipt = router.send(TARGET, "when you are back", SENDER)
    agent.running = True
    due()
    assert held.lookup(receipt["id"])["status"] == "delivered"


def test_a_queued_message_expires_after_the_hold_limit(agent):
    receipt = router.send(TARGET, "when you are back", SENDER)
    due(now=time.time() + held.MAX_HOLD_SECONDS + 1)
    assert held.lookup(receipt["id"])["detail"] == f"{TARGET} did not run again within 7 days"


def test_a_queued_message_whose_transcript_was_deleted_expires(agent):
    receipt = router.send(TARGET, "when you are back", SENDER)
    agent.transcript.unlink()
    due(now=time.time() + held.GONE_SECONDS + 1)
    assert held.lookup(receipt["id"])["detail"] == f"{TARGET} no longer exists on this machine"


def test_an_idle_held_message_waits_while_its_session_is_not_running(agent):
    agent.running, agent.status = True, "busy"
    receipt = router.send(TARGET, "after your turn", SENDER, when="idle")
    agent.running = False
    due(now=time.time() + held.GONE_SECONDS + 1)
    assert held.lookup(receipt["id"])["detail"] == f"queued until {TARGET} runs again"


def test_a_queued_send_without_a_bridge_says_to_start_it(agent):
    agent.bridge = False
    receipt = router.send(TARGET, "when you are back", SENDER)
    assert "one-conv live serve" in receipt["warning"]


def test_an_fyi_to_a_session_that_is_not_running_is_filed_for_its_feed(agent):
    receipt = router.send(TARGET, "build is green", SENDER, fyi=True)
    assert receipt["status"] == "stored FYI"


def test_live_status_shows_a_queued_message(agent):
    receipt = router.send(TARGET, "when you are back", SENDER)
    output = CliRunner().invoke(build_live_group(["one-conv"]), ["status", receipt["id"]]).output
    assert output == f"queued until {TARGET} runs again\n"


def test_an_old_held_store_gains_the_until_column(tmp_path):
    held.store_path().parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(held.store_path()) as db:
        db.execute("CREATE TABLE held (key TEXT PRIMARY KEY, id TEXT, target TEXT NOT NULL, sender TEXT NOT NULL,"
                   " text TEXT NOT NULL, held REAL NOT NULL, seen REAL NOT NULL, status TEXT NOT NULL, detail TEXT,"
                   " finished REAL, delivery TEXT, acked INTEGER NOT NULL DEFAULT 0)")
    held.hold("a" * 32, TARGET, "user", "text", until=held.RUNNING, running=False)
    assert held.lookup("a" * 32)["until"] == held.RUNNING


def test_the_stored_session_takes_its_cwd_from_the_transcript(agent):
    assert claude.stored_session(STOPPED_ID).cwd == "/work"


def test_an_id_that_could_escape_the_projects_folder_has_no_transcript(agent):
    assert claude.stored_transcript("../x") is None


# --- through the relay ---------------------------------------------------------------------------

@pytest.fixture
def box(hub, agent, monkeypatch):  # noqa: F811 -- `hub` is the imported fixture
    """This machine as node `box` on the loopback relay, with its bridge."""
    for name in ("ONE_CONV_HUB_URL", "ONE_CONV_HUB_TOKEN", "ONE_CONV_HUB_NODE"):
        monkeypatch.delenv(name, raising=False)
    client = hubclient.HubClient(hub.url, hub.box_token, "box")
    node = bridge.Bridge(client, "box", bridge.Ingress(bridge.bridge_dir() / "ingress.db"))
    node.publish()
    return node


def post(hub, to=f"box/{TARGET}", **extra):  # noqa: F811
    message = {"id": uuid.uuid4().hex, "to": to, "from": "claude:aaa", "text": "when you are back", **extra}
    hub.mac.post(message)
    return message


def outcome(hub, message):  # noqa: F811
    return hub.mac.request("GET", f"/v1/messages/{message['id']}")["recipients"][0]["outcome"]


def test_a_relay_message_to_a_session_that_is_not_running_is_acked_queued(hub, box):  # noqa: F811
    message = post(hub)
    box.step(wait=0)
    assert outcome(hub, message) == "queued"


def test_a_relay_message_to_a_session_that_is_not_running_is_not_delivered_yet(hub, box, agent):  # noqa: F811
    post(hub)
    box.step(wait=0)
    assert agent.received == []


def test_a_queued_relay_message_reaches_the_session_once_it_runs(hub, box, agent):  # noqa: F811
    post(hub)
    box.step(wait=0)
    agent.running = True
    due()
    assert len(agent.received) == 1


def test_the_relay_sender_sees_the_final_outcome_once_the_session_ran(hub, box, agent):  # noqa: F811
    message = post(hub)
    box.step(wait=0)
    agent.running = True
    due()
    box.step(wait=0)
    assert outcome(hub, message) == "accepted"


def test_a_relay_message_to_an_unknown_claude_session_is_refused(hub, box):  # noqa: F811
    message = post(hub, to="box/claude:ffffffff-0000-0000-0000-000000000000")
    box.step(wait=0)
    assert outcome(hub, message) == "refused"


def test_a_named_session_that_is_not_running_is_published(hub, box):  # noqa: F811
    names.set_name("dormant", TARGET, is_live=lambda address: False)
    box.publish()
    assert box.directory[f"box/{TARGET}"]["status"] == claude.NOT_RUNNING


def test_the_name_of_a_session_that_is_not_running_reaches_it_through_the_relay(hub, box):  # noqa: F811
    names.set_name("dormant", TARGET, is_live=lambda address: False)
    box.publish()
    message = post(hub, to="@dormant")
    box.step(wait=0)
    assert outcome(hub, message) == "queued"


def test_a_relay_without_queued_is_told_held(hub, box, monkeypatch):  # noqa: F811
    acks = []
    original = box.client.request

    def old_relay(method, path, body=None):
        if path == "/v1/acks":
            acks.append(body["outcome"])
            if body["outcome"] == "queued":
                raise hubclient.HubRefused(400, "outcome must be one of accepted, refused, unconfirmed, held")
        return original(method, path, body)
    monkeypatch.setattr(box.client, "request", old_relay)
    post(hub)
    box.step(wait=0)
    assert acks == ["queued", "held"]


def test_live_status_shows_a_message_queued_on_the_receiving_machine(hub, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ONE_CONV_HUB_URL", hub.url)
    monkeypatch.setenv("ONE_CONV_HUB_TOKEN", hub.box_token)
    monkeypatch.setenv("ONE_CONV_HUB_NODE", "box")
    sender = hubclient.HubClient(hub.url, hub.box_token, "box")
    sender.request("PUT", "/v1/sessions", {"sessions": [{"address": "omp:worker-1"}]})
    message = {"id": uuid.uuid4().hex, "to": "mac/claude:stopped", "from": "omp:worker-1", "text": "hi"}
    sender.post(message)
    delivery = hub.mac.request("GET", "/v1/inbox?wait=0")["messages"][0]["delivery"]
    hub.mac.request("POST", "/v1/acks", {"delivery": delivery, "outcome": "queued"})
    output = CliRunner().invoke(build_live_group(["one-conv"]), ["status", message["id"]]).output
    assert output == "queued until mac/claude:stopped runs again\n"

