"""HTTPS to the relay over few connections, on networks that drop the ones past a limit.

Behind Google Cloud's address translator a VM may hold 64 connections to one address, those
closed in the last two minutes included; further ones hang. So requests go through the bridge's
open connections when it runs (see shared.py). Otherwise a process keeps its own open between
requests, and one that does not open is replaced within seconds.
"""

import errno
import http.client
import io
import select
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
import urllib.response
from pathlib import Path

from .model import live_home

FIRST_ATTEMPT = 1.5  # Seconds; doubled every round, so that a slow network still connects.
IDLE_SECONDS = 60  # The bridge publishes every 15 seconds, so its connection stays open.
CLOSED_TLS = (ssl.SSLEOFError, ssl.SSLZeroReturnError)
IDLE_KEPT = 4  # Per host; more requests at once open connections that close after use.
# How a request tells the bridge its patience, and how the bridge says it got no answer from the relay.
TIMEOUT_HEADER, FAILED_HEADER = "X-One-Conv-Timeout", "X-One-Conv-Failed"
OTHER_HOST = "this bridge serves another relay"
NO_ROUTE = {errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT}


def create_connection(address: tuple[str, int], timeout: float | None = 15, source_address=None,
                      clock=time.monotonic) -> socket.socket:
    """Connect to ADDRESS, on a new socket after each silent attempt, within TIMEOUT seconds in all.

    Repeating is safe: nothing was sent on a connection that never opened. Only silence is
    repeated; when every address answers with an error, that error is raised at once.
    """
    if not isinstance(timeout, (int, float)):
        return socket.create_connection(address, source_address=source_address)
    deadline, attempt = clock() + timeout, FIRST_ATTEMPT
    infos = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
    while True:
        silent, failure = None, None
        for family, kind, protocol, _, target in infos:
            left = deadline - clock()
            if left <= 0:
                break
            try:
                connection = socket.socket(family, kind, protocol)
            except OSError as error:
                failure = failure or error
                continue
            try:
                connection.settimeout(min(attempt, left))
                if source_address:
                    connection.bind(source_address)
                connection.connect(target)
                connection.settimeout(timeout)
                return connection
            except TimeoutError as error:
                connection.close()
                silent = error
            except OSError as error:
                connection.close()
                # A missing IPv6 route says less than what another address answered.
                if failure is None or failure.errno in NO_ROUTE:
                    failure = error
        if clock() >= deadline:
            raise TimeoutError(f"no connection within {timeout:g}s")
        if silent is None:
            raise failure or OSError(f"no address for {address[0]}")
        attempt *= 2


class _Connection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = create_connection


def _readable(sock: socket.socket) -> bool:
    if hasattr(select, "poll"):  # select() refuses file numbers above 1023.
        poll = select.poll()
        poll.register(sock, select.POLLIN)
        return bool(poll.poll(0))
    return bool(select.select([sock], [], [], 0)[0])


class Pool:
    """Open connections that wait for their next request; one request uses a connection at a time."""

    def __init__(self, clock=time.time, kept: int = IDLE_KEPT):
        self.kept = kept
        # The monotonic clock stops while a laptop sleeps, and its connections die meanwhile.
        self.clock, self.lock = clock, threading.Lock()
        self.idle: dict[tuple, list[tuple[float, http.client.HTTPConnection]]] = {}

    def take(self, key: tuple) -> http.client.HTTPConnection | None:
        """The most recently used open connection for KEY, or None."""
        while True:
            with self.lock:
                rows = self.idle.get(key)
                if not rows:
                    return None
                since, connection = rows.pop()
            # Nothing is due on an idle connection: data there is the server closing it.
            if connection.sock and 0 <= self.clock() - since < IDLE_SECONDS and not _readable(connection.sock):
                return connection
            connection.close()

    def give(self, key: tuple, connection: http.client.HTTPConnection) -> None:
        with self.lock:
            rows = self.idle.setdefault(key, [])
            rows.append((self.clock(), connection))
            surplus = rows.pop(0)[1] if len(rows) > self.kept else None
        if surplus:
            surplus.close()

    def obtain(self, key: tuple, create, timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        """A connection for one request, and whether an earlier request used it."""
        kept = self.take(key)
        return kept or create(), kept is not None

    def send(self, key: tuple, create, method: str, path: str, body, headers: dict, timeout: float):
        """(status, reason, headers, body) of one request, on a kept connection when there is one."""
        while True:
            connection, kept = self.obtain(key, create, timeout)
            if kept:
                connection.sock.settimeout(timeout)
            try:
                connection.request(method, path, body, headers)
                response = connection.getresponse()
                content = response.read()
            except (ConnectionError, *CLOSED_TLS):
                connection.close()
                # The server closed it as the request left. Only a read is safe to send again.
                if kept and method == "GET":
                    continue
                raise
            except BaseException:
                connection.close()
                raise
            if response.will_close:
                connection.close()
            else:
                self.give(key, connection)
            return response.status, response.reason, response.headers, content


POOL = Pool()


def shared_socket() -> Path:
    return live_home() / "bridge" / "relay.sock"


class _Shared(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(shared_socket()))


def through_bridge(host: str, method: str, path: str, body, headers: dict, timeout: float):
    """(status, reason, headers, body) as `Pool.send` gives them, or None when the bridge cannot take the request."""
    if not hasattr(socket, "AF_UNIX") or not shared_socket().exists():
        return None
    connection = _Shared(host, timeout=timeout + 5)  # The bridge gives up first, and says why.
    try:
        try:
            connection.connect()
        except OSError:  # Nobody listens there any more.
            return None
        try:
            connection.request(method, path, body, {**headers, "Host": host, TIMEOUT_HEADER: str(timeout)})
            response = connection.getresponse()
            content = response.read()
        except (ConnectionError, http.client.HTTPException):  # The bridge stopped meanwhile.
            if method == "GET":  # Only a read is safe to send again.
                return None
            raise
    finally:
        connection.close()
    failure = response.headers.get(FAILED_HEADER)
    if failure == OTHER_HOST:
        return None
    if failure is not None:
        raise OSError(failure)
    return response.status, response.reason, response.headers, content


class HTTPSHandler(urllib.request.HTTPSHandler):
    """urllib's https over kept connections; a request through a proxy gets its own."""

    connection, pool = _Connection, POOL

    def https_open(self, request):
        if request._tunnel_host:
            return self.do_open(_Connection, request, context=self._context)
        return self._send(request)

    def _send(self, request):
        headers = {**request.unredirected_hdrs, **request.headers}
        try:
            wanted = request.get_method(), request.selector, request.data, headers, request.timeout
            status, reason, answered, content = through_bridge(request.host, *wanted) or self.pool.send(
                (self.connection, request.host), lambda: self.connection(request.host, timeout=request.timeout), *wanted)
        except OSError as error:
            raise urllib.error.URLError(error) from error
        except http.client.HTTPException as error:
            # A cut-off or garbled answer is a lost connection; its text is not ours to repeat.
            raise urllib.error.URLError(type(error).__name__) from None
        response = urllib.response.addinfourl(io.BytesIO(content), answered, request.full_url, status)
        response.msg = reason
        return response
