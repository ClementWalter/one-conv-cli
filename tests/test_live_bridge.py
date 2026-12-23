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
"""The bridge against a real loopback hub: ingress at most once, fyi never wakes, outbox, remote sends, ssh forward.

Most tests record adapter calls; human ingress writes to a disposable OMP inbox.
"""

import json
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

uvicorn = pytest.importorskip("uvicorn")
pytest.importorskip("starlette")

from one_conv.live import bridge, held, hubclient, router, tunnel
from one_conv.live.hub import Hub, application
from one_conv.live.model import LiveSession, envelope

SESSION = LiveSession("omp", "worker-1", "/work", "worker")


def serve_app(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False, timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)

    def stop():
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()
    return f"http://127.0.0.1:{sock.getsockname()[1]}", stop


@pytest.fixture
def hub(tmp_path):
    """A hub with node `mac` (session claude:aaa, named lead) and node `box` (this machine)."""
    state = Hub(str(tmp_path / "hub.db"))
    url, stop = serve_app(application(state))
    mac = hubclient.HubClient(url, state.add_token("mac"), "mac")
    mac.request("PUT", "/v1/sessions", {"sessions": [{"address": "claude:aaa", "name": "lead", "title": "Lead"}]})
    yield SimpleNamespace(state=state, url=url, mac=mac, box_token=state.add_token("box"))
    stop()


@pytest.fixture
def delivered(tmp_path, monkeypatch):
    """This machine runs SESSION; what its adapter receives is recorded here."""
    monkeypatch.setenv("ONE_CONV_LIVE_DIR", str(tmp_path / "live"))
    for name in ("ONE_CONV_HUB_URL", "ONE_CONV_HUB_TOKEN", "ONE_CONV_HUB_NODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(router, "list_all", lambda harness=None: [SESSION] if harness in (None, "omp") else [])
    received = []
    monkeypatch.setitem(router.ADAPTERS, "omp", SimpleNamespace(deliver=lambda s, text: received.append(text) or "queued"))
    return received


@pytest.fixture
def box(hub, delivered):
    client = hubclient.HubClient(hub.url, hub.box_token, "box")
    node = bridge.Bridge(client, "box", bridge.Ingress(bridge.bridge_dir() / "ingress.db"))
    node.publish()
    return node


def post(hub, **extra):
    message = {"id": uuid.uuid4().hex, "to": "box/omp:worker-1", "from": "claude:aaa", "text": "run the tests", **extra}
    hub.mac.post(message)
    return message


def outcome(hub, message):
    return hub.mac.request("GET", f"/v1/messages/{message['id']}")["recipients"][0]["outcome"]


@pytest.mark.parametrize(("address", "human"), [
    ("user", True), ("mac/user", True), ("omp:user", False), ("mac/omp:user", False),
    ("INVALID/user", False), ("../user", False), ("mac/user/extra", False),
])
def test_sender_objects_classify_only_reserved_human_addresses(address, human):
    wrapped = envelope("Please review.", bridge.RemoteSender(address))
    assert ('kind="human"' in wrapped) is human


def test_remote_human_sender_object_is_answered_in_the_conversation():
    wrapped = envelope("Please review.", bridge.RemoteSender("mac/user"))
    assert "Answer in this conversation" in wrapped


def test_remote_human_sender_object_has_no_invalid_direct_reply():
    wrapped = envelope("Please review.", bridge.RemoteSender("mac/user"))
    assert 'to="mac/user"' not in wrapped


def test_agent_identity_takes_precedence_over_a_human_origin():
    wrapped = envelope("Please review.", bridge.RemoteSender("mac/omp:user"), origin="user")
    assert 'kind="human"' not in wrapped


@pytest.fixture
def human_omp_delivery(hub, tmp_path, monkeypatch):
    """Push a hub human message through the real bridge into an isolated OMP inbox."""
    for name, variable in (("claude", "CLAUDE_CONFIG_DIR"), ("codex", "CODEX_HOME"), ("omp", "OMP_HOME"),
                           ("cursor", "ONE_CONV_CURSOR_HOME"), ("live", "ONE_CONV_LIVE_DIR")):
        directory = tmp_path / name
        directory.mkdir(exist_ok=True)
        monkeypatch.setenv(variable, str(directory))
    registry = tmp_path / "live" / "omp"
    registry.mkdir()
    (registry / "worker-1.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": "worker-1"}))
    client = hubclient.HubClient(hub.url, hub.box_token, "box")
    node = bridge.Bridge(client, "box", bridge.Ingress(bridge.bridge_dir() / "ingress.db"))
    node.publish()
    hub.mac.post({"id": uuid.uuid4().hex, "to": "box/omp:worker-1", "from": "user",
                  "text": "Please review the release."})
    node.step(wait=0)
    path = next((tmp_path / "live" / "inbox" / "omp" / "worker-1").glob("*.json"))
    return json.loads(path.read_text())["text"]


def test_real_bridge_human_ingress_is_marked_human(human_omp_delivery):
    assert 'from="mac/user" kind="human"' in human_omp_delivery


def test_real_bridge_human_ingress_asks_for_an_answer_in_the_conversation(human_omp_delivery):
    assert "Answer in this conversation" in human_omp_delivery


def test_real_bridge_human_ingress_has_no_invalid_human_route(human_omp_delivery):
    assert 'to="mac/user"' not in human_omp_delivery


def test_a_push_from_another_machine_reaches_the_local_adapter(hub, box, delivered):
    post(hub)
    box.step(wait=0)
    assert len(delivered) == 1


def test_the_envelope_gives_the_full_return_route(hub, box, delivered):
    post(hub)
    box.step(wait=0)
    assert 'to="mac/claude:aaa"' in delivered[0]


def test_the_envelope_names_the_remote_sender(hub, box, delivered):
    post(hub)
    box.step(wait=0)
    assert 'from-handle="@lead"' in delivered[0]


def test_the_sender_sees_the_adapter_accepted_it(hub, box):
    message = post(hub)
    box.step(wait=0)
    assert outcome(hub, message) == "accepted"


def test_a_delivery_handed_out_again_is_not_delivered_twice(hub, box, delivered):
    post(hub)
    item = box.client.request("GET", "/v1/inbox?wait=0")["messages"][0]
    box.handle(item)
    box.handle(item)
    assert len(delivered) == 1


def test_a_delivery_claimed_before_a_restart_is_reported_unconfirmed(hub, box, delivered):
    message = post(hub)
    item = box.client.request("GET", "/v1/inbox?wait=0")["messages"][0]
    box.ingress.claim(item)  # The previous bridge stopped right after claiming.
    restarted = bridge.Bridge(box.client, "box", bridge.Ingress(bridge.bridge_dir() / "ingress.db"))
    restarted.step(wait=0)
    assert (outcome(hub, message), delivered) == ("unconfirmed", [])


def test_an_fyi_does_not_wake_the_session(hub, box, delivered):
    post(hub, mode="fyi", reply="none")
    box.step(wait=0)
    assert delivered == []


def test_an_fyi_is_filed_for_the_feed(hub, box):
    post(hub, mode="fyi", reply="none", text="build is green")
    box.step(wait=0)
    assert "build is green" in router.fyi_inbox("omp:worker-1").read_text()


def test_a_push_expecting_no_reply_still_wakes(hub, box, delivered):
    post(hub, reply="none")
    box.step(wait=0)
    assert 'reply="none"' in delivered[0]


def test_a_session_not_live_here_is_refused(hub, box, monkeypatch):
    message = post(hub)
    monkeypatch.setattr(router, "list_all", lambda harness=None: [])
    box.step(wait=0)
    assert outcome(hub, message) == "refused"


def test_an_adapter_that_cannot_confirm_is_unconfirmed(hub, box, monkeypatch):
    unknown = "unconfirmed: the harness neither accepted nor refused it. Do not resend"
    monkeypatch.setitem(router.ADAPTERS, "omp", SimpleNamespace(deliver=lambda s, text: unknown))
    message = post(hub)
    box.step(wait=0)
    assert outcome(hub, message) == "unconfirmed"


def test_an_adapter_failure_is_unconfirmed(hub, box, monkeypatch):
    def fail(session, text):
        raise RuntimeError("socket closed mid-write")
    monkeypatch.setitem(router.ADAPTERS, "omp", SimpleNamespace(deliver=fail))
    message = post(hub)
    box.step(wait=0)
    assert outcome(hub, message) == "unconfirmed"


def test_publishing_lists_this_machines_sessions_on_the_hub(hub, box):
    assert "box/omp:worker-1" in box.directory


@pytest.fixture
def slow_listing(hub, delivered):
    """A bridge whose first listing succeeded and whose next one hangs until the test ends."""
    release, calls = threading.Event(), []

    def list_all(harness=None):
        calls.append(harness)
        if len(calls) > 1:
            release.wait(30)
        return [SESSION]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(router, "list_all", list_all)
        listing = bridge.Listing(seconds=0)
        listing.start()
        deadline = time.monotonic() + 10
        while len(calls) < 2 and time.monotonic() < deadline:
            time.sleep(.01)
        client = hubclient.HubClient(hub.url, hub.box_token, "box")
        yield bridge.Bridge(client, "box", bridge.Ingress(bridge.bridge_dir() / "ingress.db"), listing=listing)
        listing.stop()
        release.set()
        listing.thread.join(timeout=10)


def test_a_hanging_listing_does_not_stop_the_lease_from_being_renewed(slow_listing):
    slow_listing.step(wait=0)
    assert "box/omp:worker-1" in slow_listing.directory


def test_a_listing_too_old_to_vouch_for_does_not_renew_the_lease(slow_listing, monkeypatch):
    monkeypatch.setattr(bridge, "LISTING_MAX_AGE", -1)
    slow_listing.step(wait=0)
    assert slow_listing.directory == {}


def test_a_listing_that_began_earlier_does_not_replace_a_newer_one(delivered):
    listing = bridge.Listing()
    listing.latest = (time.monotonic() + 60, ["newer"])
    listing.refresh()
    assert listing.latest[1] == ["newer"]


def queued(text="queued while offline"):
    message = {"id": uuid.uuid4().hex, "to": "mac/claude:aaa", "from": "omp:worker-1", "text": text}
    hubclient.queue(message)
    return message


@pytest.fixture
def restarting(hub, delivered):
    client = hubclient.HubClient(hub.url, hub.box_token, "box")
    return bridge.Bridge(client, "box", bridge.Ingress(bridge.bridge_dir() / "ingress.db"), listing=bridge.Listing())


def test_a_restarting_bridge_waits_for_a_listing_before_draining(restarting, monkeypatch):
    sent = []
    queued()
    monkeypatch.setattr(restarting.client, "post", sent.append)
    restarting.step(wait=0)
    assert sent == []


def test_a_restarted_bridge_posts_queued_work_after_its_first_listing(hub, restarting):
    message = queued()
    restarting.step(wait=0)
    restarting.listing.refresh()
    restarting.step(wait=0)
    assert [row["id"] for row in hub.mac.request("GET", "/v1/inbox?wait=0")["messages"]] == [message["id"]]


@pytest.mark.parametrize("sender", ["user", "unknown"])
def test_a_terminal_send_does_not_wait_for_the_first_listing(hub, restarting, sender):
    message = {"id": uuid.uuid4().hex, "to": "mac/claude:aaa", "from": sender, "text": "first"}
    hubclient.queue(message)
    restarting.step(wait=0)
    assert [row["id"] for row in hub.mac.request("GET", "/v1/inbox?wait=0")["messages"]] == [message["id"]]


def test_a_long_outage_does_not_spend_the_senders_grace_period(restarting):
    message = queued()
    path = hubclient.outbox() / f"{message['id']}.json"
    os.utime(path, (time.time(), time.time() - 601))
    restarting.publish([])
    restarting.step(wait=0)
    assert path.exists()


def test_a_sender_that_never_ran_here_is_refused_when_missing(sending):
    with pytest.raises(router.LiveError, match="this node published"):
        router.send("mac/claude:aaa", "invalid sender", LiveSession("omp", "absent"))


@pytest.mark.parametrize("status, sender", [(400, SESSION), (403, SESSION), (409, SESSION), (None, LiveSession("omp", "absent"))])
def test_immediate_refusals_leave_no_reason_file(sending, monkeypatch, status, sender):
    if status:
        answering(monkeypatch, refuse(status))
    try:
        router.send("mac/claude:aaa", "refused", sender)
    except router.LiveError:
        assert list(hubclient.outbox().glob("*.reason")) == []
    else:
        pytest.fail("the relay did not refuse the message")


@pytest.fixture
def last_report(sending, restarting, monkeypatch):
    with monkeypatch.context() as patch:
        answering(patch, refuse(503))
        message = router.send("mac/claude:aaa", "my final report", SESSION)
    monkeypatch.setattr(router, "list_all", lambda harness=None: [])
    restarting.listing.refresh()
    restarting.step(wait=0)
    return message["id"]


def test_the_last_report_survives_its_senders_exit(sending, last_report):
    assert [row["id"] for row in sending.mac.request("GET", "/v1/inbox?wait=0")["messages"]] == [last_report]


def test_the_senders_publication_expires_with_the_last_report(restarting, last_report):
    restarting.publish()
    assert "box/omp:worker-1" not in restarting.directory


def test_a_pending_report_does_not_publish_its_sender_as_running(restarting, last_report):
    assert restarting.directory["box/omp:worker-1"]["status"] == "not running"


def test_an_unpublished_sender_survives_an_incomplete_listing(restarting):
    message = queued()
    restarting.publish([])
    assert hubclient.drain(restarting.client)["waiting"] == [message["id"]]


def test_an_unpublished_sender_does_not_block_another_sender(restarting):
    queued()
    later = {"id": uuid.uuid4().hex, "to": "mac/claude:aaa", "from": "user", "text": "later"}
    hubclient.queue(later)
    assert hubclient.drain(restarting.client)["sent"] == [later["id"]]


def test_an_unpublished_sender_eventually_leaves_the_queue(restarting):
    message = queued()
    path = hubclient.outbox() / f"{message['id']}.json"
    os.utime(path, (time.time(), time.time() - 601))
    restarting.drain_outbox()
    assert (path.parent / "refused" / path.name).exists()


def test_a_send_survives_an_outage_during_publication(sending, monkeypatch):
    hubclient.configured().request("PUT", "/v1/sessions", {"sessions": []})

    def offline(hub):
        raise hubclient.HubUnavailable("offline")

    monkeypatch.setattr(bridge, "publish_sessions", offline)
    result = router.send("mac/claude:aaa", "keep me", SESSION)
    assert [p.stem for p in hubclient.outbox().glob("*.json")] == [result["id"]]


def test_the_outbox_is_posted_under_its_own_id(hub, box):
    message = queued()
    box.drain_outbox()
    assert hub.mac.request("GET", "/v1/inbox?wait=0")["messages"][0]["id"] == message["id"]


def test_a_posted_outbox_message_leaves_the_outbox(hub, box):
    queued()
    box.drain_outbox()
    assert list(hubclient.outbox().glob("*.json")) == []


def test_an_outbox_message_the_hub_already_has_is_not_delivered_twice(hub, box):
    message = queued()
    box.client.post(message)  # The first post's response was lost; the CLI queued it anyway.
    box.drain_outbox()
    assert len(hub.mac.request("GET", "/v1/inbox?wait=0")["messages"]) == 1


@pytest.fixture
def sending(hub, delivered, monkeypatch):
    """`live send` on this machine (box) with the bridge's hub configured."""
    monkeypatch.setenv("ONE_CONV_HUB_URL", hub.url)
    monkeypatch.setenv("ONE_CONV_HUB_TOKEN", hub.box_token)
    monkeypatch.setenv("ONE_CONV_HUB_NODE", "box")
    hubclient.HubClient(hub.url, hub.box_token).request(
        "PUT", "/v1/sessions", {"sessions": [{"address": "omp:worker-1"}]})
    return hub


def test_a_send_to_another_machine_goes_through_the_hub(sending):
    router.send("mac/claude:aaa", "hello mac", SESSION)
    assert sending.mac.request("GET", "/v1/inbox?wait=0")["messages"][0]["text"] == "hello mac"


def test_a_send_to_a_name_another_machine_published_goes_through_the_relay(sending):
    router.send("@lead", "hello lead", SESSION)
    assert sending.mac.request("GET", "/v1/inbox?wait=0")["messages"][0]["to"] == "claude:aaa"


@pytest.fixture
def image_sent_to_mac(sending, tmp_path):
    """A send with one PNG to a session on mac; yields the delivery mac's bridge takes."""
    image = tmp_path / "shot.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 40)
    router.send("mac/claude:aaa", "see this", SESSION, images=[str(image)])
    return sending.mac.request("GET", "/v1/inbox?wait=0")["messages"][0]


def test_an_image_sent_to_another_machine_travels_as_an_attachment(image_sent_to_mac):
    assert image_sent_to_mac["attachments"][0]["media_type"] == "image/png"


def test_an_image_sent_to_another_machine_is_fetchable_by_its_receiver(sending, image_sent_to_mac):
    ident = image_sent_to_mac["attachments"][0]["id"]
    assert sending.mac.download(f"/v1/attachments/{ident}")[0] == "image/png"


def test_an_fyi_to_another_machine_is_posted_as_fyi(sending):
    router.send("mac/claude:aaa", "fyi", SESSION, fyi=True)
    assert sending.mac.request("GET", "/v1/inbox?wait=0")["messages"][0]["mode"] == "fyi"


def test_a_send_to_this_machines_own_prefix_is_delivered_here(sending, delivered):
    router.send("box/omp:worker-1", "local after all", None, origin="user")
    assert len(delivered) == 1


def test_a_send_while_the_hub_is_down_is_queued(sending, monkeypatch):
    monkeypatch.setenv("ONE_CONV_HUB_URL", "http://127.0.0.1:9")
    receipt = router.send("mac/claude:aaa", "later", SESSION)
    assert receipt["status"].startswith("queued for the relay")


def test_a_post_cut_off_after_the_hub_stored_it_stays_in_the_outbox(sending, monkeypatch):
    real_post = hubclient.HubClient.post

    def post_then_die(client, message):
        real_post(client, message)
        raise KeyboardInterrupt  # The sender is killed before it reads the hub's answer.
    monkeypatch.setattr(hubclient.HubClient, "post", post_then_die)
    with pytest.raises(KeyboardInterrupt):
        router.send("mac/claude:aaa", "exactly once", SESSION)
    assert len(list(hubclient.outbox().glob("*.json"))) == 1


def test_resuming_a_cut_off_post_does_not_deliver_it_twice(sending, monkeypatch):
    real_post = hubclient.HubClient.post

    def post_then_die(client, message):
        real_post(client, message)
        raise KeyboardInterrupt
    monkeypatch.setattr(hubclient.HubClient, "post", post_then_die)
    with pytest.raises(KeyboardInterrupt):
        router.send("mac/claude:aaa", "exactly once", SESSION)
    monkeypatch.setattr(hubclient.HubClient, "post", real_post)
    bridge.Bridge(hubclient.HubClient(sending.url, sending.box_token, "box"), "box",
                  bridge.Ingress(bridge.bridge_dir() / "ingress.db")).drain_outbox()
    assert len(sending.mac.request("GET", "/v1/inbox?wait=0")["messages"]) == 1


def test_a_posted_send_leaves_nothing_in_the_outbox(sending):
    router.send("mac/claude:aaa", "hello mac", SESSION)
    assert list(hubclient.outbox().glob("*.json")) == []


@pytest.fixture
def stale_forward(hub, delivered, monkeypatch):
    """hub.json naming an ssh forward whose process is gone, and another program now on its port."""
    finished = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True,
                              text=True, check=True)
    squatter = socket.socket()
    squatter.bind(("127.0.0.1", 0))
    squatter.listen()
    squatter.settimeout(0.3)
    bridge._write_private(bridge.bridge_dir() / "hub.json", {
        "url": f"http://127.0.0.1:{squatter.getsockname()[1]}", "node": "box", "token": hub.box_token,
        "tunnel_pid": int(finished.stdout)})
    yield squatter
    squatter.close()


def test_a_send_through_a_dead_forward_is_queued(stale_forward):
    assert router.send("mac/claude:aaa", "secret", SESSION)["status"].startswith("queued for the relay")


def test_a_send_through_a_dead_forward_never_reaches_the_port(stale_forward):
    router.send("mac/claude:aaa", "secret", SESSION)
    with pytest.raises(TimeoutError):
        stale_forward.accept()


def test_a_send_through_the_live_forward_reaches_the_hub(hub, delivered, tmp_path, monkeypatch):
    fake_ssh(tmp_path, monkeypatch, FAKE_SSH)
    forward = tunnel.Tunnel("hub-box", int(hub.url.rsplit(":", 1)[1]))
    url = forward.open(seconds=10)
    try:
        bridge._write_private(bridge.bridge_dir() / "hub.json", {
            "url": url, "node": "box", "token": hub.box_token, "tunnel_pid": forward.process.pid})
        hubclient.HubClient(url, hub.box_token).request("PUT", "/v1/sessions", {"sessions": [{"address": "omp:worker-1"}]})
        router.send("mac/claude:aaa", "through ssh", SESSION)
    finally:
        forward.close()
    assert hub.mac.request("GET", "/v1/inbox?wait=0")["messages"][0]["text"] == "through ssh"


def answering(monkeypatch, answer):
    """HubClient.post runs `answer(client, message, real_post)` instead of only posting."""
    real_post = hubclient.HubClient.post
    monkeypatch.setattr(hubclient.HubClient, "post", lambda client, message: answer(client, message, real_post))


def refuse(status):
    def answer(client, message, real_post):
        raise hubclient.HubRefused(status, "injected")
    return answer


@pytest.mark.parametrize("status", [500, 502, 503, 429, 401])
def test_a_send_answered_with_a_retryable_status_stays_queued(sending, monkeypatch, status):
    answering(monkeypatch, refuse(status))
    router.send("mac/claude:aaa", "keep me", SESSION)
    assert len(list(hubclient.outbox().glob("*.json"))) == 1


def test_a_send_whose_answer_is_not_a_receipt_stays_queued(sending, monkeypatch):
    answering(monkeypatch, lambda client, message, real_post: {})
    router.send("mac/claude:aaa", "keep me", SESSION)
    assert len(list(hubclient.outbox().glob("*.json"))) == 1


@pytest.mark.parametrize("rows", [[{}], [None], [{"to": "mac/claude:aaa"}], [{"to": 1, "status": "stored"}]])
def test_a_send_whose_receipt_rows_are_malformed_stays_queued(sending, monkeypatch, rows):
    answering(monkeypatch, lambda client, message, real_post: {"id": message["id"], "recipients": rows})
    router.send("mac/claude:aaa", "keep me", SESSION)
    assert len(list(hubclient.outbox().glob("*.json"))) == 1


def test_a_receipt_with_no_recipients_clears_the_record(sending, monkeypatch):
    answering(monkeypatch, lambda client, message, real_post: {"id": message["id"], "recipients": []})
    router.send("mac/claude:aaa", "nobody else is there", SESSION)
    assert list(hubclient.outbox().glob("*.json")) == []


@pytest.fixture
def removed_under_the_drain(hub, box, monkeypatch):
    """Two queued messages; a concurrent send removes the first just as the drain looks at it."""
    first, second = queued("first"), queued("second")
    vanishing = hubclient.outbox() / f"{first['id']}.json"
    real_stat = Path.stat

    def stat(path, *args, **kwargs):
        if path == vanishing and os.path.exists(path):  # Path.exists would call this stat again.
            path.unlink()  # The sender got its receipt and removed its record.
        return real_stat(path, *args, **kwargs)
    monkeypatch.setattr(Path, "stat", stat)
    box.drain_outbox()
    monkeypatch.setattr(Path, "stat", real_stat)
    return second


def test_a_drain_survives_a_record_removed_under_it(hub, removed_under_the_drain):
    texts = [m["text"] for m in hub.mac.request("GET", "/v1/inbox?wait=0")["messages"]]
    assert texts == ["second"]


@pytest.fixture
def stored_then_failed(sending, monkeypatch):
    """A send the hub stored but answered 500, then resumed by the bridge's drain."""
    real_post = hubclient.HubClient.post

    def store_then_fail(client, message, _):
        real_post(client, message)
        raise hubclient.HubRefused(500, "injected after commit")
    answering(monkeypatch, store_then_fail)
    router.send("mac/claude:aaa", "exactly once", SESSION)
    monkeypatch.setattr(hubclient.HubClient, "post", real_post)
    bridge.Bridge(hubclient.HubClient(sending.url, sending.box_token, "box"), "box",
                  bridge.Ingress(bridge.bridge_dir() / "ingress.db")).drain_outbox()
    return sending


def test_a_send_answered_500_after_the_hub_stored_it_is_delivered_once(stored_then_failed):
    assert len(stored_then_failed.mac.request("GET", "/v1/inbox?wait=0")["messages"]) == 1


def test_a_send_answered_500_after_the_hub_stored_it_is_resumed_from_the_outbox(stored_then_failed):
    assert list(hubclient.outbox().glob("*.json")) == []


@pytest.fixture
def conflicting_resend(sending):
    """A message posted, then the same id posted with other text."""
    client = hubclient.HubClient(sending.url, sending.box_token, "box")
    message = {"id": uuid.uuid4().hex, "to": "mac/claude:aaa", "from": "omp:worker-1", "text": "original"}
    hubclient.submit(client, message)
    return client, {**message, "text": "changed"}


def test_a_conflicting_resend_is_refused(conflicting_resend):
    client, changed = conflicting_resend
    with pytest.raises(hubclient.HubRefused):
        hubclient.submit(client, changed)


def test_a_conflicting_resend_leaves_nothing_queued(conflicting_resend):
    client, changed = conflicting_resend
    with pytest.raises(hubclient.HubRefused):
        hubclient.submit(client, changed)
    assert list(hubclient.outbox().glob("*.json")) == []


@pytest.fixture
def pending(delivered):
    message = {"id": uuid.uuid4().hex, "to": "mac/claude:aaa", "from": "omp:worker-1", "text": "original"}
    hubclient.queue(message)
    return message


def test_queuing_a_pending_id_with_other_content_is_refused(pending):
    with pytest.raises(hubclient.PendingConflict, match="already waiting with different content"):
        hubclient.queue({**pending, "text": "changed"})


def test_queuing_a_pending_id_with_other_content_keeps_the_first(pending):
    with pytest.raises(hubclient.PendingConflict):
        hubclient.queue({**pending, "text": "changed"})
    assert json.loads((hubclient.outbox() / f"{pending['id']}.json").read_text())["text"] == "original"


def test_queuing_a_pending_id_again_with_the_same_content_is_accepted(pending):
    assert hubclient.queue(dict(pending)) == hubclient.outbox() / f"{pending['id']}.json"


def test_the_outbox_record_is_readable_only_by_its_user(pending):
    assert stat.S_IMODE((hubclient.outbox() / f"{pending['id']}.json").stat().st_mode) == 0o600


def test_draining_keeps_a_message_the_hub_answers_503(hub, box, monkeypatch):
    queued()
    answering(monkeypatch, refuse(503))
    box.drain_outbox()
    assert len(list(hubclient.outbox().glob("*.json"))) == 1


def test_draining_sets_aside_a_message_the_hub_refuses_for_good(hub, box, monkeypatch):
    message = queued()
    answering(monkeypatch, refuse(400))
    box.drain_outbox()
    assert (hubclient.outbox() / "refused" / f"{message['id']}.json").exists()


def test_a_send_to_another_machine_without_a_hub_is_refused(delivered):
    with pytest.raises(router.LiveError, match="needs this machine's bridge"):
        router.send("mac/claude:aaa", "hello", SESSION)


@pytest.mark.parametrize("target, node", [
    ("mac/claude:aaa", "mac"),
    ("mac/nothing", None),
    ("Mac/claude:aaa", None),
    ("claude:aaa", None),
])
def test_remote_address_recognises_only_node_slash_address(target, node):
    assert router.remote_address(target)[0] == node


# ssh ------------------------------------------------------------------------------------

FAKE_SSH = '''#!{python}
"""Stands in for ssh -N -L 127.0.0.1:P:127.0.0.1:H: forwards local port P to H on this machine."""
import socket, sys, threading
spec = sys.argv[sys.argv.index("-L") + 1]
_, port, _, target = spec.split(":")
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("127.0.0.1", int(port)))
server.listen()
def pipe(a, b):
    try:
        while data := a.recv(65536):
            b.sendall(data)
    except OSError:
        pass
    finally:
        b.close()
while True:
    client, _ = server.accept()
    upstream = socket.create_connection(("127.0.0.1", int(target)))
    threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
    threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()
'''


def fake_ssh(tmp_path, monkeypatch, body: str) -> None:
    folder = tmp_path / "bin"
    folder.mkdir()
    script = folder / "ssh"
    script.write_text(body.replace("{python}", sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


def test_the_ssh_command_is_fixed_and_non_interactive():
    assert tunnel.command("me@hub-box", 4000, 8789) == [
        "ssh", "-N", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "-L", "127.0.0.1:4000:127.0.0.1:8789",
        "--", "me@hub-box"]


@pytest.mark.parametrize("hub", ["ssh://-oProxyCommand=x", "ssh://host;rm", "ssh://a b", "ssh://", "https://x"])
def test_an_unsafe_ssh_destination_is_refused(hub):
    with pytest.raises(tunnel.TunnelError):
        tunnel.destination(hub)


def test_the_hub_answers_through_the_ssh_forward(hub, tmp_path, monkeypatch):
    fake_ssh(tmp_path, monkeypatch, FAKE_SSH)
    forward = tunnel.Tunnel("hub-box", int(hub.url.rsplit(":", 1)[1]))
    try:
        node = hubclient.HubClient(forward.open(seconds=10), hub.box_token).request("GET", "/v1/whoami")["node"]
    finally:
        forward.close()
    assert node == "box"


def test_an_ssh_that_exits_is_reported(tmp_path, monkeypatch):
    fake_ssh(tmp_path, monkeypatch, "#!/bin/sh\necho 'Host key verification failed.' >&2\nexit 255\n")
    with pytest.raises(tunnel.TunnelError, match="Host key verification failed"):
        tunnel.Tunnel("hub-box", 8789).open(seconds=5)


def test_another_program_on_the_port_is_not_taken_for_the_tunnel(tmp_path, monkeypatch):
    fake_ssh(tmp_path, monkeypatch, "#!/bin/sh\nexec sleep 30\n")
    squatter = socket.socket()
    squatter.bind(("127.0.0.1", 0))
    squatter.listen()
    monkeypatch.setattr(tunnel, "_free_port", lambda: squatter.getsockname()[1])
    try:
        with pytest.raises(tunnel.TunnelError, match="did not open"):
            tunnel.Tunnel("hub-box", 8789).open(seconds=1.5)
    finally:
        squatter.close()


# serve ----------------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def short_poll(monkeypatch):
    """A stop is noticed after the current long-poll, so keep it short here; archive sync never runs."""
    monkeypatch.setattr(bridge, "POLL_SECONDS", 0.5)
    monkeypatch.setattr(bridge, "ArchiveLanes", lambda: SimpleNamespace(poll=lambda *args: False, stop=lambda: None))

def test_serve_delivers_and_acks_until_stopped(hub, delivered):
    done = threading.Event()
    thread = threading.Thread(target=bridge.serve, args=(hub.url, "box", hub.box_token),
                              kwargs={"stopping": done.is_set}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while "box/omp:worker-1" not in {s["address"] for s in hub.mac.request("GET", "/v1/sessions")["sessions"]}:
        assert time.monotonic() < deadline
        time.sleep(0.1)
    message = post(hub)
    while outcome(hub, message) == "stored":
        assert time.monotonic() < deadline
        time.sleep(0.1)
    done.set()
    thread.join(timeout=15)
    assert outcome(hub, message) == "accepted"


def test_serve_writes_the_hub_config_only_its_user_can_read(hub, delivered):
    done = threading.Event()
    thread = threading.Thread(target=bridge.serve, args=(hub.url, "box", hub.box_token),
                              kwargs={"stopping": done.is_set}, daemon=True)
    thread.start()
    path = bridge.bridge_dir() / "hub.json"
    deadline = time.monotonic() + 10
    while not path.exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    done.set()
    thread.join(timeout=15)
    assert (stat.S_IMODE(path.stat().st_mode), json.loads(path.read_text())["node"]) == (0o600, "box")


@pytest.fixture
def replaced_forward(hub, delivered, tmp_path, monkeypatch):
    """A bridge whose ssh forward dies right after its first publish, mid-step, with its port retaken.

    The rest of that step (directory, outbox, inbox) would go to whatever now holds the port;
    yields that program's socket once the bridge has run on.
    """
    fake_ssh(tmp_path, monkeypatch, FAKE_SSH)
    squatter = socket.socket()
    squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    real_put = hubclient.HubClient.request
    taken = []

    def request(client, method, path, body=None):
        answer = real_put(client, method, path, body)
        if method == "PUT" and path == "/v1/sessions" and not taken:
            settings = json.loads((bridge.bridge_dir() / "hub.json").read_text())
            os.kill(settings["tunnel_pid"], signal.SIGKILL)
            deadline = time.monotonic() + 5
            while True:
                try:
                    squatter.bind(("127.0.0.1", int(settings["url"].rsplit(":", 1)[1])))
                    break
                except OSError:
                    assert time.monotonic() < deadline
                    time.sleep(0.02)
            squatter.listen()
            taken.append(True)
        return answer
    monkeypatch.setattr(hubclient.HubClient, "request", request)
    queued("must not leak")
    done = threading.Event()
    thread = threading.Thread(target=bridge.serve, args=("ssh://hub-box", "box", hub.box_token),
                              kwargs={"hub_port": int(hub.url.rsplit(":", 1)[1]), "stopping": done.is_set},
                              daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not taken:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    time.sleep(1)
    done.set()
    thread.join(timeout=15)
    squatter.settimeout(0.3)
    yield squatter
    squatter.close()


def test_the_bridge_never_talks_to_a_program_that_took_its_forward_port(replaced_forward):
    with pytest.raises(TimeoutError):
        replaced_forward.accept()


def test_serve_refuses_a_token_issued_to_another_node(hub, delivered):
    assert bridge.serve(hub.url, "laptop", hub.box_token, stopping=lambda: False) == 1


@pytest.mark.parametrize("cut", ["held", "publication", "accepted"])
def test_bridge_finishes_a_held_request_across_a_reconnect(hub, delivered, monkeypatch, cut):
    message = post(hub, to="box", mode="request")
    request = hubclient.HubClient.request
    held_seen = disconnected = completed = False

    def interrupt(client, method, path, body=None):
        nonlocal held_seen, disconnected, completed
        ack = body.get("outcome") if path == "/v1/acks" else None
        publication = held_seen and method == "PUT" and path == "/v1/sessions"
        if not disconnected and ((cut == "publication" and publication) or cut == ack == "accepted"):
            disconnected = True
            raise hubclient.HubUnavailable("lost connection before sending")
        result = request(client, method, path, body)
        if ack == "held":
            held_seen = True
            if cut == "held" and not disconnected:
                disconnected = True
                raise hubclient.HubUnavailable("lost connection after sending")
        if ack == "accepted":
            completed = True
        return result

    monkeypatch.setattr(bridge.provision, "handle", lambda *_: ("accepted", {"address": "box/omp:worker-1"}))
    monkeypatch.setattr(hubclient.HubClient, "request", interrupt)
    monkeypatch.setattr(bridge, "POLL_SECONDS", 0.1)
    deadline = time.monotonic() + 12
    bridge.serve(hub.url, "box", hub.box_token, stopping=lambda: completed or time.monotonic() > deadline)
    assert (disconnected, outcome(hub, message)) == (True, "accepted")


def test_a_second_bridge_on_the_same_machine_is_refused(hub, delivered):
    held = Path(bridge.bridge_dir() / "serve.lock")
    held.parent.mkdir(parents=True, exist_ok=True)
    with held.open("a") as handle:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert bridge.serve(hub.url, "box", hub.box_token, stopping=lambda: False) == 1


@pytest.fixture
def sent_to_mac(sending):
    """A message from this machine to mac, as `live status` will look it up."""
    return router.send("mac/claude:aaa", "status me", SESSION)["id"]


def live_status(*args):
    from click.testing import CliRunner

    from one_conv.live.cli import build_live_group
    return CliRunner().invoke(build_live_group(["one-conv"]), ["status", *args]).output


def test_live_status_shows_a_hub_message_stored_until_handed_over(sent_to_mac):
    assert live_status(sent_to_mac) == "stored: mac/claude:aaa\n"


def test_live_status_dates_a_message_still_waiting_here(delivered):
    message = queued()
    assert live_status(message["id"]).startswith("queued here since ")


def test_live_status_explains_a_missing_publication(restarting):
    message = queued()
    restarting.drain_outbox()
    assert "sender not published" in live_status(message["id"])


def test_live_status_names_a_temporary_failure_without_repeating_the_message(sending, monkeypatch):
    answering(monkeypatch, refuse(503))
    result = router.send("mac/claude:aaa", "private", SESSION)
    record = json.loads(live_status(result["id"], "--json"))
    assert (record["status"], record["reason"], "private" in str(record)) == ("queued", "HTTP 503 Service Unavailable", False)


@pytest.fixture
def bounced(box, monkeypatch):
    message = queued()
    answering(monkeypatch, refuse(403))
    box.drain_outbox()
    box.drain_outbox()
    return message["id"]


def test_live_status_explains_a_final_refusal_even_without_a_relay(bounced):
    assert live_status(bounced) == "refused: HTTP 403 Forbidden\n"


def test_a_bridge_notifies_the_sender_once_of_a_final_refusal(bounced, delivered):
    assert [bounced in text and 'reply="none"' in text for text in delivered] == [True]


def test_a_successful_retry_replaces_the_local_refusal(box, sending, monkeypatch):
    message = queued()
    with monkeypatch.context() as patch:
        answering(patch, refuse(403))
        box.drain_outbox()
    hubclient.submit(box.client, message)
    assert live_status(message["id"]) == "stored: mac/claude:aaa\n"


def test_a_temporary_failure_does_not_notify_the_sender(box, monkeypatch, delivered):
    queued()
    answering(monkeypatch, refuse(503))
    box.drain_outbox()
    assert delivered == []


def test_a_refusal_never_reaches_a_session_with_a_similar_address(box, monkeypatch, delivered):
    hubclient.queue({"id": uuid.uuid4().hex, "from": "omp:worker", "to": "mac/claude:aaa", "text": "test"})
    answering(monkeypatch, refuse(403))
    box.drain_outbox()
    assert delivered == []


def test_live_status_shows_what_the_receiving_harness_did(sending, sent_to_mac):
    delivery = sending.mac.request("GET", "/v1/inbox?wait=0")["messages"][0]["delivery"]
    sending.mac.request("POST", "/v1/acks", {"delivery": delivery, "outcome": "accepted"})
    assert live_status(sent_to_mac) == "accepted: mac/claude:aaa\n"


def test_live_status_shows_a_message_held_on_the_receiving_machine(sending, sent_to_mac):
    delivery = sending.mac.request("GET", "/v1/inbox?wait=0")["messages"][0]["delivery"]
    sending.mac.request("POST", "/v1/acks", {"delivery": delivery, "outcome": "held"})
    assert live_status(sent_to_mac) == "held until mac/claude:aaa is idle\n"


def test_live_status_shows_a_message_waiting_for_a_paused_agent_elsewhere(sending, sent_to_mac, monkeypatch):
    delivery = sending.mac.request("GET", "/v1/inbox?wait=0")["messages"][0]["delivery"]
    sending.mac.request("POST", "/v1/acks", {"delivery": delivery, "outcome": "held"})
    monkeypatch.setattr(router, "remote_sessions", lambda: [{"address": "mac/claude:aaa", "status": "paused"}])
    assert live_status(sent_to_mac) == "held until mac/claude:aaa is resumed\n"


@pytest.fixture
def busy(delivered, monkeypatch):
    """SESSION mid-turn; set `state["status"] = "idle"` to end its turn."""
    state = {"status": "busy"}

    def listing(harness=None):
        session = LiveSession("omp", "worker-1", "/work", "worker", state["status"])
        return [session] if harness in (None, "omp") else []
    monkeypatch.setattr(router, "list_all", listing)
    return state


def test_an_idle_push_to_a_busy_session_is_not_delivered_yet(hub, box, busy, delivered):
    post(hub, when="idle")
    box.step(wait=0)
    assert delivered == []


def test_the_sender_sees_an_idle_push_to_a_busy_session_held(hub, box, busy):
    message = post(hub, when="idle")
    box.step(wait=0)
    assert outcome(hub, message) == "held"


def test_a_held_push_reaches_the_session_once_it_is_idle(hub, box, busy, delivered):
    post(hub, when="idle")
    box.step(wait=0)
    busy["status"] = "idle"
    held.deliver_due(router.list_all, router.ADAPTERS)
    assert len(delivered) == 1


def test_a_held_push_keeps_the_senders_message_id(hub, box, busy, delivered):
    message = post(hub, when="idle")
    box.step(wait=0)
    busy["status"] = "idle"
    held.deliver_due(router.list_all, router.ADAPTERS)
    assert f'id="{message["id"]}"' in delivered[0]


def test_the_sender_sees_a_held_push_accepted_once_delivered(hub, box, busy):
    message = post(hub, when="idle")
    box.step(wait=0)
    busy["status"] = "idle"
    held.deliver_due(router.list_all, router.ADAPTERS)
    box.step(wait=0)
    assert outcome(hub, message) == "accepted"


def test_a_held_delivery_handed_out_again_is_not_delivered_twice(hub, box, busy, delivered):
    post(hub, when="idle")
    item = box.client.request("GET", "/v1/inbox?wait=0")["messages"][0]
    box.handle(item)
    box.handle(item)
    busy["status"] = "idle"
    held.deliver_due(router.list_all, router.ADAPTERS)
    held.deliver_due(router.list_all, router.ADAPTERS)
    assert len(delivered) == 1


def test_an_idle_push_to_an_idle_session_is_delivered_at_once(hub, box, busy, delivered):
    busy["status"] = "idle"
    post(hub, when="idle")
    box.step(wait=0)
    assert len(delivered) == 1


def test_a_held_push_whose_session_ended_is_refused_to_the_sender(hub, box, busy, monkeypatch):
    message = post(hub, when="idle")
    box.step(wait=0)
    monkeypatch.setattr(router, "list_all", lambda harness=None: [])
    held.deliver_due(router.list_all, router.ADAPTERS, now=time.time() + held.GONE_SECONDS + 1)
    box.step(wait=0)
    assert outcome(hub, message) == "refused"


def test_an_idle_send_to_another_machine_carries_when(sending):
    router.send("mac/claude:aaa", "after your turn", SESSION, when="idle")
    assert sending.mac.request("GET", "/v1/inbox?wait=0")["messages"][0]["when"] == "idle"


def test_an_idle_send_through_a_relay_that_carries_when_has_no_warning(sending):
    receipt = router.send("mac/claude:aaa", "after your turn", SESSION, when="idle")
    assert "warning" not in receipt


def test_an_idle_send_through_a_relay_that_drops_when_warns(sending, monkeypatch):
    def strip_when(client, message, real_post):
        receipt = real_post(client, {key: value for key, value in message.items() if key != "when"})
        return {key: value for key, value in receipt.items() if key != "when"}
    answering(monkeypatch, strip_when)
    receipt = router.send("mac/claude:aaa", "after your turn", SESSION, when="idle")
    assert "delivered at once" in receipt["warning"]


def test_a_relay_without_the_held_outcome_leaves_the_delivery_pending(hub, box, busy, monkeypatch):
    message = post(hub, when="idle")
    real_request = hubclient.HubClient.request

    def no_held(client, method, path, body=None):
        if path == "/v1/acks" and body["outcome"] == "held":
            raise hubclient.HubRefused(400, "outcome must be one of accepted, refused, unconfirmed")
        return real_request(client, method, path, body)
    monkeypatch.setattr(hubclient.HubClient, "request", no_held)
    box.step(wait=0)
    assert outcome(hub, message) == "stored"


def test_the_relay_takes_a_swarm_watchers_message_to_another_machine(sending):
    from one_conv.live import swarm_watch
    swarm_watch._send("mac/claude:aaa", "the lead is quiet")
    assert sending.mac.request("GET", "/v1/inbox?wait=0")["messages"][0]["text"].endswith("the lead is quiet")
