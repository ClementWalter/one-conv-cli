"""Box requests use authenticated relay deliveries and independent opt-ins."""

import json
import threading
import time

import click
import pytest
from click.testing import CliRunner

from one_conv.live import box_create, bridge, bridge_cli, hubclient, provision, remote, teleport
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


def test_discovery_skips_a_broker_whose_login_expired(monkeypatch):
    def ask(node, kind, timeout, **kwargs):
        if node == "expired":
            raise remote.Refused("login expired")
        return {"boxes": []}

    monkeypatch.setattr(remote, "_relay", lambda: hubclient.HubClient("http://127.0.0.1", "", "source"))
    monkeypatch.setattr(remote.nodes, "listed", lambda client: [{"node": "expired", "online": True},
                                                               {"node": "provider", "online": True}])
    monkeypatch.setattr(remote, "call", ask)
    assert remote.broker() == "provider"


def test_discovery_allows_time_for_a_busy_broker(monkeypatch):
    def ask(node, kind, timeout, **kwargs):
        if timeout < 30:
            raise remote.Unreachable("login check still running")
        return {"boxes": []}

    monkeypatch.setattr(remote, "_relay", lambda: hubclient.HubClient("http://127.0.0.1", "", "source"))
    monkeypatch.setattr(remote.nodes, "listed", lambda client: [{"node": "busy", "online": True}])
    monkeypatch.setattr(remote, "call", ask)
    assert remote.broker() == "busy"


def test_stale_online_leases_all_expire_in_one_round(hub, monkeypatch):
    silent = [{"node": f"silent-{index}", "online": True} for index in range(9)]
    wave = threading.Barrier(len(silent), timeout=5)

    def ask(*args, **kwargs):
        wave.wait()
        raise remote.Unreachable("stopped bridge")

    monkeypatch.setattr(remote, "_relay", lambda: hub.mac)
    monkeypatch.setattr(remote.nodes, "listed", lambda client: silent)
    monkeypatch.setattr(remote, "call", ask)
    with pytest.raises(remote.Refused, match="no online broker"):
        remote.broker()


def test_discovery_stops_polling_as_soon_as_a_broker_answers(monkeypatch):
    waiting = threading.Event()
    cancelled = threading.Event()

    def ask(node, kind, timeout, _sleep):
        if node == "slow":
            waiting.set()
            try:
                _sleep(3)
            except remote.Unreachable:
                cancelled.set()
                raise
        waiting.wait(1)
        return {"boxes": ["target"]}

    monkeypatch.setattr(remote, "_relay", lambda: hubclient.HubClient("http://127.0.0.1", "", "source"))
    monkeypatch.setattr(remote.nodes, "listed", lambda client: [{"node": "slow", "online": True},
                                                               {"node": "ready", "online": True}])
    monkeypatch.setattr(remote, "call", ask)
    assert (remote.broker("target"), cancelled.is_set()) == ("ready", True)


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


def test_authenticated_relay_round_trip(answering, monkeypatch):
    monkeypatch.setattr(box_create, "logged_in", lambda: True)
    bridge.save_preferences(accept_boxes=True)
    assert remote.call("box", "box-probe", timeout=5) == {"boxes": []}


def test_opt_in_without_a_coder_login_does_not_advertise_a_broker(answering, monkeypatch):
    monkeypatch.setattr(box_create, "logged_in", lambda: False)
    bridge.save_preferences(accept_boxes=True)
    with pytest.raises(remote.Refused, match="coder login"):
        remote.call("box", "box-probe", timeout=5)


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


@pytest.mark.parametrize("status", [404, 429, 503])
def test_failed_status_lookup_cannot_prove_an_agent_did_not_start(hub, monkeypatch, status):
    request = hubclient.HubClient.request

    def interrupt(client, method, path, body=None):
        if path.startswith("/v1/messages/"):
            raise hubclient.HubRefused(status, "status lookup failed")
        return request(client, method, path, body)

    monkeypatch.setattr(remote, "_relay", lambda: hub.mac)
    monkeypatch.setattr(hubclient.HubClient, "request", interrupt)
    with pytest.raises(remote.Unreachable):
        remote.call("box", "agent-start", timeout=0)


def test_expired_delivery_does_not_block_the_next_answer(box, monkeypatch):
    received = []

    def accept(client, method, path, body):
        if body["delivery"] == "expired":
            raise hubclient.HubRefused(404, "no such delivery for this node")
        received.append(body["delivery"])

    monkeypatch.setattr(hubclient.HubClient, "request", accept)
    box.requests.put_back([("expired", "accepted", {}), ("next", "accepted", {})])
    box.ack_finished_requests()
    assert received == ["next"]


def test_a_revoked_node_is_distinct_from_a_network_cut(hub, monkeypatch):
    monkeypatch.setattr(remote, "_relay", lambda: hub.mac)
    with pytest.raises(remote.Gone):
        remote.call("revoked", "agent-screen")


def test_self_requests_need_no_relay_opt_in(hub, monkeypatch):
    monkeypatch.setattr(box_create, "logged_in", lambda: True)
    monkeypatch.setattr(remote, "_relay", lambda: hub.mac)
    assert remote.call("mac", "box-probe") == {"boxes": []}
