"""Box requests use authenticated relay deliveries and independent opt-ins."""

import json
import threading
import time

import click
import pytest
from click.testing import CliRunner

from one_conv.live import bridge, bridge_cli, hubclient, provision, remote, teleport
from test_live_bridge import box, delivered, hub


def item(operation, **fields):
    return {"from": "source/user", "mode": "request", "to": "bridge", "created": time.time(),
            "text": json.dumps({"kind": operation}), **fields}


def test_teleports_do_not_allow_renting():
    assert "--accept-boxes" in provision.handle(item("box-create"), "manager", {provision.ACCEPT_KEY: True})[1]["error"]


def test_renting_does_not_allow_running_agents_here():
    assert "--accept-teleport" in provision.handle(item("agent-start"), "manager", {remote.ACCEPT_KEY: True})[1]["error"]


@pytest.mark.parametrize("changes", [{"kind": "guest"}, {"from": "guest:visitor"}, {"from": "source/guest:visitor"},
                                     {"to": "omp:session"}, {"mode": "push"}, {"created": 1}])
def test_untrusted_or_expired_deliveries_are_refused(changes):
    assert provision.handle(item("box-probe", **changes), "manager", {remote.ACCEPT_KEY: True})[0] == "refused"


@pytest.mark.parametrize("flag, expected", [("--accept-boxes", True), ("--no-accept-boxes", False)])
def test_broker_opt_in_is_saved(flag, expected):
    group = click.Group("live")
    bridge_cli.add_bridge_commands(group, ["one-conv"])
    CliRunner().invoke(group, ["serve", flag])
    assert bridge.settings()[remote.ACCEPT_KEY] is expected


def test_switching_relays_requires_fresh_broker_consent():
    bridge.save_settings("first", "provider", 1, "", accept_boxes=True)
    bridge.save_settings("second", "provider", 1, "")
    assert not bridge.settings().get(remote.ACCEPT_KEY)


def test_discovery_skips_offline_and_self(monkeypatch):
    monkeypatch.setattr(remote, "_relay", lambda: hubclient.HubClient("http://127.0.0.1", "", "source"))
    monkeypatch.setattr(remote.nodes, "listed", lambda client: [{"node": "source", "online": True},
                                                               {"node": "asleep", "online": False},
                                                               {"node": "provider", "online": True}])
    monkeypatch.setattr(remote, "call", lambda *args, **kw: {"boxes": ["target"]})
    assert remote.broker("target") == "provider"


@pytest.fixture
def answering(hub, box, monkeypatch):
    monkeypatch.setattr(remote, "_relay", lambda: hub.mac)
    stopped = threading.Event()

    def loop():
        while not stopped.is_set():
            box.step(wait=0.1)

    worker = threading.Thread(target=loop, daemon=True)
    worker.start()
    yield box
    stopped.set()
    worker.join(timeout=5)


def test_authenticated_relay_round_trip(answering):
    bridge.save_preferences(accept_boxes=True)
    assert remote.call("box", "box-probe", timeout=5) == {"boxes": []}


def test_a_refusal_is_distinct_from_a_network_cut(answering):
    with pytest.raises(remote.Refused, match="accept-boxes"):
        remote.call("box", "box-probe", timeout=5)


def test_a_stopped_bridge_cannot_prove_an_agent_ended(hub, monkeypatch):
    monkeypatch.setattr(remote, "_relay", lambda: hub.mac)
    with pytest.raises(remote.Unreachable):
        remote.call("box", "agent-screen", timeout=0)


def test_a_lost_reply_is_not_a_refusal(monkeypatch):
    monkeypatch.setattr(remote, "_relay", lambda: hubclient.HubClient("http://127.0.0.1", "", "source"))
    monkeypatch.setattr(teleport, "post_request", lambda *args: "delivery")
    monkeypatch.setattr(teleport, "wait_answer", lambda *args: ("unconfirmed", {}))
    with pytest.raises(remote.Unreachable):
        remote.call("box", "agent-stop")


def test_a_result_awaiting_ack_is_still_in_flight():
    requests = bridge.Requests("box", lambda delivery: ("accepted", {}))
    requests._work({"delivery": "done"})
    assert requests.is_running("done")


def test_a_revoked_node_is_distinct_from_a_network_cut(hub, monkeypatch):
    monkeypatch.setattr(remote, "_relay", lambda: hub.mac)
    with pytest.raises(remote.Gone):
        remote.call("revoked", "agent-screen")


def test_self_requests_need_no_relay_opt_in(hub, monkeypatch):
    monkeypatch.setattr(remote, "_relay", lambda: hub.mac)
    assert remote.call("mac", "box-probe") == {"boxes": []}
