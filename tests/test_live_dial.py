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
"""Connections to the relay on a network that drops some of them in silence."""

import errno
import http.client
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from one_conv.live import dial

V4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))
V4_OTHER = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.2", 443))
V6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0))
SILENT, NO_ROUTE = TimeoutError("timed out"), OSError(errno.ENETUNREACH, "Network is unreachable")
REFUSED = ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")


class Network:
    """Sockets whose connect() follows a script: None connects, an error is raised; silence costs its timeout."""

    def __init__(self, monkeypatch, infos, script):
        self.now, self.script, self.tried, self.waits, self.sockets = 0.0, list(script), [], [], []
        monkeypatch.setattr(dial.socket, "getaddrinfo", lambda *args, **kwargs: infos)
        monkeypatch.setattr(dial.socket, "socket", self.open)

    def open(self, *args):
        self.sockets.append(Socket(self))
        return self.sockets[-1]

    def dial(self, timeout=15):
        return dial.create_connection(("relay.example", 443), timeout, clock=lambda: self.now)


class Socket:
    def __init__(self, network):
        self.network, self.timeout, self.closed = network, None, False

    def settimeout(self, value):
        self.timeout = value

    def connect(self, target):
        self.network.tried.append(target[0])
        self.network.waits.append(self.timeout)
        answer = self.network.script.pop(0) if self.network.script else SILENT
        if answer is SILENT:
            self.network.now += self.timeout
        if answer is not None:
            raise answer

    def close(self):
        self.closed = True


def test_a_silent_connection_is_replaced_by_a_new_socket(monkeypatch):
    network = Network(monkeypatch, [V4], [SILENT, None])
    assert network.dial() is network.sockets[1]


def test_a_dropped_connection_costs_seconds_not_the_whole_timeout(monkeypatch):
    network = Network(monkeypatch, [V4], [SILENT, None])
    network.dial()
    assert network.now == dial.FIRST_ATTEMPT


def test_a_silent_socket_is_closed(monkeypatch):
    network = Network(monkeypatch, [V4], [SILENT, None])
    network.dial()
    assert network.sockets[0].closed


def test_a_missing_ipv6_route_does_not_end_the_attempts(monkeypatch):
    network = Network(monkeypatch, [V4, V6], [SILENT, NO_ROUTE, None])
    network.dial()
    assert network.tried == ["192.0.2.1", "2001:db8::1", "192.0.2.1"]


def test_the_next_address_is_tried_after_a_silent_one(monkeypatch):
    network = Network(monkeypatch, [V4, V4_OTHER], [SILENT, None])
    network.dial()
    assert network.tried == ["192.0.2.1", "192.0.2.2"]


def test_attempts_grow_so_that_a_slow_network_connects(monkeypatch):
    network = Network(monkeypatch, [V4], [SILENT, SILENT, None])
    network.dial()
    assert network.waits == [1.5, 3.0, 6.0]


def test_a_connection_keeps_the_callers_timeout(monkeypatch):
    network = Network(monkeypatch, [V4], [None])
    assert network.dial(timeout=9).timeout == 9


def test_a_network_that_stays_silent_ends_at_the_timeout(monkeypatch):
    network = Network(monkeypatch, [V4], [])
    with pytest.raises(TimeoutError):
        network.dial(timeout=15)
    assert network.now == 15


def test_a_refused_connection_is_not_repeated(monkeypatch):
    network = Network(monkeypatch, [V4], [REFUSED])
    with pytest.raises(ConnectionRefusedError):
        network.dial()


def test_a_refusal_is_reported_rather_than_the_missing_ipv6_route(monkeypatch):
    network = Network(monkeypatch, [V6, V4], [NO_ROUTE, REFUSED])
    with pytest.raises(ConnectionRefusedError):
        network.dial()


def test_an_https_request_connects_this_way():
    assert dial._Connection("relay.example")._create_connection is dial.create_connection



class Server(ThreadingHTTPServer):
    """Answers each request with its connection's number, and counts connections and requests."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Answer)
        self.connections, self.requests, self.drop, self.hang_up, self.gate = 0, [], False, False, None


class Answer(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.server.connections += 1
        self.served = 0

    def do_GET(self):
        self.server.requests.append(self.command)
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.server.gate:
            self.server.gate.wait(5)
        self.served += 1
        if self.server.drop and self.served > 1:
            self.close_connection = True
            return
        status = {"/missing": 404, "/moved": 302}.get(self.path, 200)
        self.send_response(status)
        self.send_header("Content-Length", "5" if self.path == "/cut" else "2")
        self.close_connection = self.path == "/cut"
        if self.server.hang_up:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b"ok")

    do_POST = do_GET

    def log_message(self, *args):
        pass


class Refuse(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@pytest.fixture
def server():
    with Server() as running:
        threading.Thread(target=running.serve_forever, daemon=True).start()
        yield running
        running.shutdown()


@pytest.fixture
def clock():
    return [0.0]


@pytest.fixture
def fetch(server, clock):
    """urllib with the handler under test, over plain http because the server has no certificate."""

    class Handler(dial.HTTPSHandler, urllib.request.HTTPHandler):
        connection, pool = http.client.HTTPConnection, dial.Pool(lambda: clock[0])

        def http_open(self, request):
            return self._send(request)

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), Refuse, Handler())

    def run(path="/", data=None):
        with opener.open(f"http://127.0.0.1:{server.server_port}{path}", data=data, timeout=5) as response:
            return response.read()

    return run


def test_requests_in_a_row_share_one_connection(server, fetch):
    for _ in range(5):
        fetch()
    assert server.connections == 1


def test_the_answer_is_read_in_full(fetch):
    assert fetch() == b"ok"


def test_an_error_answer_raises_with_its_status(fetch):
    with pytest.raises(urllib.error.HTTPError, match="404"):
        fetch("/missing")


def test_an_error_answer_keeps_the_connection(server, fetch):
    with pytest.raises(urllib.error.HTTPError):
        fetch("/missing")
    fetch()
    assert server.connections == 1


def test_a_redirect_is_not_followed(server, fetch):
    with pytest.raises(urllib.error.HTTPError, match="302"):
        fetch("/moved")


def test_a_connection_idle_for_too_long_is_not_used(server, fetch, clock):
    fetch()
    clock[0] = dial.IDLE_SECONDS
    fetch()
    assert server.connections == 2


def test_a_connection_from_before_the_clock_was_set_back_is_not_used(server, fetch, clock):
    fetch()
    clock[0] = -1
    fetch()
    assert server.connections == 2


def test_time_spent_asleep_counts_as_idle():
    assert dial.POOL.clock is time.time


class Closing:
    """A kept connection whose next request meets ERROR."""

    def __init__(self, error):
        self.error, (self.sock, self.other) = error, socket.socketpair()

    def request(self, *args):
        raise self.error

    def close(self):
        self.sock.close()
        self.other.close()


@pytest.mark.parametrize("error", [ssl.SSLEOFError(), ssl.SSLZeroReturnError(), BrokenPipeError()], ids=lambda e: type(e).__name__)
def test_a_read_is_sent_again_when_tls_was_just_closed(server, error):
    pool, key = dial.Pool(), ("host",)
    pool.give(key, Closing(error))
    answer = pool.send(key, lambda: http.client.HTTPConnection("127.0.0.1", server.server_port), "GET", "/", None, {}, 5)
    assert answer[0] == 200


def test_a_connection_the_server_ends_is_not_kept(server, fetch):
    server.hang_up = True
    fetch()
    fetch()
    assert server.connections == 2


def test_a_read_on_a_connection_that_just_closed_is_sent_again(server, fetch):
    fetch()
    server.drop = True
    assert fetch() == b"ok"


def test_a_write_on_a_connection_that_just_closed_is_not_sent_twice(server, fetch):
    fetch()
    server.drop = True
    with pytest.raises(urllib.error.URLError):
        fetch(data=b"{}")
    assert server.requests.count("POST") == 1


def test_an_answer_cut_short_is_a_lost_connection(fetch):
    with pytest.raises(urllib.error.URLError, match="IncompleteRead"):
        fetch("/cut", data=b"{}")


def test_a_garbled_answer_is_not_quoted(server, fetch, monkeypatch):
    monkeypatch.setattr(Answer, "do_GET", lambda self: self.wfile.write(b"private text\r\n\r\n"))
    with pytest.raises(urllib.error.URLError) as raised:
        fetch()
    assert "private" not in str(raised.value)


def test_a_write_whose_answer_was_cut_short_is_not_sent_twice(server, fetch):
    fetch()
    with pytest.raises(urllib.error.URLError):
        fetch("/cut", data=b"{}")
    assert server.requests.count("POST") == 1


def test_requests_at_once_do_not_share_a_connection(server, fetch):
    server.gate = threading.Event()
    with ThreadPoolExecutor(3) as pool:
        jobs = [pool.submit(fetch) for _ in range(3)]
        while len(server.requests) < 3:
            threading.Event().wait(0.01)
        server.gate.set()
        assert [job.result() for job in jobs] == [b"ok"] * 3


def test_only_a_few_idle_connections_are_kept():
    pool, key = dial.Pool(), ("host",)
    for _ in range(dial.IDLE_KEPT + 3):
        pool.give(key, http.client.HTTPConnection("127.0.0.1"))
    assert len(pool.idle[key]) == dial.IDLE_KEPT


def test_every_relay_client_of_a_process_shares_the_connections():
    assert dial.HTTPSHandler().pool is dial.HTTPSHandler().pool


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
