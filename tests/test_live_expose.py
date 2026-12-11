"""`live expose`: forwarding a held browser request to 127.0.0.1, the relay client's proxy choice, and the round trip on the Worker.

The round trip runs only with ONE_CONV_TEST_RELAY_WORKER=1 (`wrangler dev --local`, no Cloudflare
account); the Python relay has no exposures.
"""

import base64
import contextlib
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

from one_conv.live import expose, hubclient


class Page(BaseHTTPRequestHandler):
    """A local server standing in for the exposed one: a page, a redirect, an echo and an oversized answer."""

    def _send(self, status: int, body: bytes, headers: dict | None = None) -> None:
        self.send_response(status)
        for name, value in {"Content-Type": "text/html; charset=utf-8", **(headers or {})}.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/tok/":
            self._send(200, b"<h1>Connect</h1>")
        elif self.path == "/tok/go":
            self._send(303, b"", {"Location": f"http://127.0.0.1:{self.server.server_port}/tok/done"})
        elif self.path == "/tok/big":
            self._send(200, b"x" * (expose.BODY_LIMIT + 1))
        else:
            self._send(404, b"no")

    def do_POST(self):
        data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self._send(200, data, {"Content-Type": self.headers.get("Content-Type", "")})

    def log_message(self, *args):
        pass


@pytest.fixture
def local():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port
    server.shutdown()


def held(method: str, path: str, body: bytes = b"", headers: list | None = None) -> dict:
    return {"rid": "0" * 32, "method": method, "path": path, "headers": headers or [],
            "body": base64.b64encode(body).decode()}


def test_forward_returns_the_local_status(local):
    assert expose.forward(local, held("GET", "/tok/"))["status"] == 200


def test_forward_returns_the_local_body(local):
    assert base64.b64decode(expose.forward(local, held("GET", "/tok/"))["body"]) == b"<h1>Connect</h1>"


def test_forward_sends_the_body(local):
    reply = expose.forward(local, held("POST", "/tok/credentials", b'{"a":1}', [["content-type", "application/json"]]))
    assert base64.b64decode(reply["body"]) == b'{"a":1}'


def test_forward_sends_the_content_type(local):
    reply = expose.forward(local, held("POST", "/tok/credentials", b"a=1", [["content-type", "application/x-www-form-urlencoded"]]))
    assert ("Content-Type", "application/x-www-form-urlencoded") in reply["headers"]


def test_forward_makes_a_redirect_to_itself_path_absolute(local):
    assert ("Location", "/tok/done") in expose.forward(local, held("GET", "/tok/go"))["headers"]


def test_forward_refuses_an_answer_over_the_limit(local):
    assert expose.forward(local, held("GET", "/tok/big"))["status"] == 502


def test_forward_answers_502_when_nothing_listens():
    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as closed:
        port = closed.server_port
    assert expose.forward(port, held("GET", "/tok/"))["status"] == 502


@pytest.mark.parametrize("location, expected", [
    ("http://127.0.0.1:8000/a?b=1", "/a?b=1"),
    ("http://localhost:8000/a", "/a"),
    ("http://127.0.0.1:8000", "/"),
    ("http://127.0.0.1:80001/a", "http://127.0.0.1:80001/a"),
    ("https://example.com/a", "https://example.com/a"),
    ("/already/relative", "/already/relative"),
])
def test_local_location(location, expected):
    assert expose.local_location(location, 8000) == expected


def proxy_handlers(client: hubclient.HubClient) -> list[dict]:
    """The proxies of the client's opener; an empty ProxyHandler handles nothing, so it is not listed."""
    return [handler.proxies for handler in client._opener.handlers if isinstance(handler, urllib.request.ProxyHandler)]


def test_an_env_proxy_client_reaches_an_https_relay_through_https_proxy(monkeypatch):
    monkeypatch.setenv("https_proxy", "http://proxy.test:3128")
    client = hubclient.HubClient("https://relay.test", "t", env_proxy=True)
    assert proxy_handlers(client)[0].get("https") == "http://proxy.test:3128"


def test_an_env_proxy_client_reaches_a_loopback_forward_directly(monkeypatch):
    monkeypatch.setenv("http_proxy", "http://proxy.test:3128")
    client = hubclient.HubClient("http://127.0.0.1:8789", "t", env_proxy=True)
    assert proxy_handlers(client) == []


def test_a_default_client_ignores_https_proxy(monkeypatch):
    monkeypatch.setenv("https_proxy", "http://proxy.test:3128")
    assert proxy_handlers(hubclient.HubClient("https://relay.test", "t")) == []


class GoneRelay:
    """A relay stub whose every poll answers 404, as for an expired exposure."""

    url = "https://relay.test"

    def request(self, method, path, body=None):
        raise hubclient.HubRefused(404, "no such exposure for this node")


def test_serve_stops_when_the_relay_drops_the_exposure():
    exposure = expose.Exposure(GoneRelay(), 8000)
    exposure.id = "x" * 43
    with pytest.raises(expose.ExposeError):
        exposure.serve(time.monotonic() + 5)


def test_relay_refuses_without_a_configured_relay(monkeypatch):
    monkeypatch.delenv("ONE_CONV_HUB_URL", raising=False)
    monkeypatch.delenv("ONE_CONV_HUB_TOKEN", raising=False)
    with pytest.raises(expose.ExposeError):
        expose.relay()


@pytest.fixture
def exposed(relay_worker, local):
    """127.0.0.1:<local> exposed on the Worker by node `mac`, served in a thread until the test ends."""
    token = relay_worker.hub().add_token("mac")
    exposure = expose.Exposure(hubclient.HubClient(relay_worker.url, token, "mac", timeout=40, env_proxy=True), local)
    url = exposure.open(60)

    def serve():
        # Closing the exposure ends the poll with the relay's 404.
        with contextlib.suppress(expose.ExposeError):
            exposure.serve(time.monotonic() + 60)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield exposure, url
    exposure.stop()
    exposure.close()
    thread.join(timeout=30)


def status(url: str) -> int:
    try:
        with urlopen(url, timeout=30) as response:
            return response.status
    except HTTPError as error:
        return error.code


def test_worker_serves_the_local_page(exposed):
    _, url = exposed
    with urlopen(url + "tok/", timeout=30) as response:
        assert response.read() == b"<h1>Connect</h1>"


def test_worker_passes_a_post_body_through(exposed):
    _, url = exposed
    request = urllib.request.Request(url + "tok/credentials", data=b'{"p":"x"}', method="POST",
                                     headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=30) as response:
        assert response.read() == b'{"p":"x"}'


def test_worker_answers_404_once_the_exposure_is_closed(exposed):
    exposure, url = exposed
    exposure.close()
    assert status(url + "tok/") == 404
