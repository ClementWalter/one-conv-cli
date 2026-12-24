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
"""Commands that send their relay requests over the connections the bridge keeps open."""

import http.client
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from one_conv.live import bridge, dial, shared


class Relay(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Answer)
        self.connections, self.seen = 0, []


class Answer(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.server.connections += 1

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.path, self.headers.get("Authorization"), body))
        self.send_response(404 if self.path == "/missing" else 200)
        self.send_header("X-Relay", "yes")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    do_GET = do_POST

    def log_message(self, *args):
        pass


@pytest.fixture
def relay():
    with Relay() as running:
        threading.Thread(target=running.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        yield running
        running.shutdown()


@pytest.fixture
def home(monkeypatch):
    # A Unix socket's path holds about 100 characters, fewer than pytest's own folders take.
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        monkeypatch.setenv("ONE_CONV_LIVE_DIR", folder)
        (Path(folder) / "bridge").mkdir()
        yield Path(folder)


@pytest.fixture
def sharing(relay, home):
    """A bridge's shared connections to the relay, over plain http because it has no certificate."""
    running = shared.Sharing(f"127.0.0.1:{relay.server_port}", connection=http.client.HTTPConnection)
    yield running
    running.stop()


@pytest.fixture
def fetch(relay):
    """One command: it keeps no connection between two calls."""

    def run(path="/", data=None, host=None, headers=None, timeout=5):
        class Handler(dial.HTTPSHandler, urllib.request.HTTPHandler):
            connection, pool = http.client.HTTPConnection, dial.Pool(kept=0)

            def http_open(self, request):
                return self._send(request)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), Handler())
        request = urllib.request.Request(f"http://{host or f'127.0.0.1:{relay.server_port}'}{path}", data, headers or {})
        with opener.open(request, timeout=timeout) as response:
            return response.read(), response.headers.get("X-Relay")
    return run


def test_commands_share_one_connection(sharing, relay, fetch):
    for _ in range(5):
        fetch()
    assert relay.connections == 1


def test_commands_at_once_stay_within_the_limit(sharing, relay, fetch):
    with ThreadPoolExecutor(60) as pool:
        list(pool.map(lambda _: fetch(), range(120)))
    assert relay.connections <= shared.REQUESTS + shared.OPENING


def test_one_connection_serves_everybody_when_no_other_opens(sharing, relay, fetch, monkeypatch):
    fetch()

    def silent(self):
        raise TimeoutError("timed out")
    monkeypatch.setattr(http.client.HTTPConnection, "connect", silent)
    with ThreadPoolExecutor(20) as pool:
        assert list(pool.map(lambda _: fetch(), range(40))) == [(b"ok", "yes")] * 40


def test_a_network_that_stays_silent_is_an_error_in_time(sharing, fetch, monkeypatch):
    monkeypatch.setattr(http.client.HTTPConnection, "connect", lambda self: time.sleep(0.05) or (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(urllib.error.URLError, match="no connection within"):
        fetch(timeout=1)


def test_request_reaches_the_relay_whole(sharing, relay, fetch):
    fetch("/v1/x?a=1", b"body", headers={"Authorization": "Bearer mine"})
    assert relay.seen == [("POST", "/v1/x?a=1", "Bearer mine", b"body")]


def test_answer_comes_back_whole(sharing, fetch):
    assert fetch() == (b"ok", "yes")


def test_error_answer_keeps_its_status(sharing, fetch):
    with pytest.raises(urllib.error.HTTPError, match="404"):
        fetch("/missing")


def test_a_relay_that_does_not_answer_is_named(sharing, relay, fetch):
    relay.shutdown()
    relay.server_close()
    with pytest.raises(urllib.error.URLError, match="refused"):
        fetch()


def test_another_relay_is_reached_directly(sharing, relay, fetch):
    fetch(host=f"localhost:{relay.server_port}")
    assert len(relay.seen) == 1


def test_only_this_user_can_open_the_socket(sharing):
    assert stat.S_IMODE(sharing.path.stat().st_mode) == 0o600


def test_commands_connect_themselves_without_a_bridge(home, fetch):
    assert fetch() == (b"ok", "yes")


def test_commands_connect_themselves_after_a_bridge_was_killed(sharing, fetch):
    sharing.server.shutdown()
    sharing.server.server_close()
    assert (sharing.path.exists(), fetch()) == (True, (b"ok", "yes"))


def test_a_new_bridge_replaces_the_socket_of_a_killed_one(sharing, relay, fetch):
    sharing.server.shutdown()
    sharing.server.server_close()
    second = shared.Sharing(f"127.0.0.1:{relay.server_port}", connection=http.client.HTTPConnection)
    fetch(), fetch()
    second.stop()
    assert relay.connections == 1


def test_a_folder_too_deep_for_a_socket_leaves_commands_on_their_own(relay, home, fetch):
    shared.Sharing("relay", path=home / ("x" * 200))
    assert fetch() == (b"ok", "yes")


@pytest.mark.parametrize(("hub", "expected"), [("https://relay.example", ["relay.example"]), ("http://127.0.0.1:9", [])])
def test_bridge_shares_its_https_relay(home, monkeypatch, hub, expected):
    hosts = []

    class Recorded:
        def __init__(self, host):
            hosts.append(host)

        def stop(self):
            pass
    monkeypatch.setattr(shared, "Sharing", Recorded)
    bridge.serve(hub, "box", "token", stopping=lambda: True)
    assert hosts == expected
