"""The bridge's open relay connections, shared with every other `one-conv` process of this machine.

A network behind an address translator allows few connections to one address: Google's gives a VM
64, and keeps a closed one counted for two minutes. A command that opened its own on every run
would use them up, and new ones would then hang. So commands hand their requests to the bridge
over a Unix socket only this user can open, and it sends them on over a few connections it keeps.

A caller sends its own token, and only requests for the bridge's own relay are passed on.
"""

import contextlib
import http.client
import logging
import os
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from . import dial

logger = logging.getLogger(__name__)

REQUESTS = 16  # At once, whatever the number of commands; the others wait for their turn.
OPENING = 4  # Connections being opened at once.
OPEN_SECONDS = 15
HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "content-length", "host", dial.TIMEOUT_HEADER.lower()}


class _Server(getattr(socketserver, "ThreadingUnixStreamServer", object)):
    daemon_threads, request_queue_size = True, 128


class Lines(dial.Pool):
    """Connections where a request takes the first one that is free, opened for it or given back by another.

    When the network lets no new connection through, one open connection still serves everybody.
    """

    def __init__(self):
        super().__init__(kept=REQUESTS)
        self.changed = threading.Condition()
        self.waiting = self.opening = 0
        self.failure: OSError | None = None

    def give(self, key, connection):
        super().give(key, connection)
        with self.changed:
            self.changed.notify()

    def obtain(self, key, create, timeout):
        deadline = time.monotonic() + timeout
        with self.changed:
            self.waiting += 1
            self.failure = None
            try:
                while (connection := self.take(key)) is None:
                    # Silence may end; an answer such as "refused" will not.
                    if self.failure and not isinstance(self.failure, TimeoutError):
                        raise self.failure
                    if self.opening < min(self.waiting, OPENING):
                        self.opening += 1
                        threading.Thread(target=self._open, args=(key, create), daemon=True).start()
                    if not self.changed.wait(deadline - time.monotonic()) and time.monotonic() >= deadline:
                        raise TimeoutError(f"no connection within {timeout:g}s")
                return connection, True
            finally:
                self.waiting -= 1

    def _open(self, key, create) -> None:
        connection, failure = create(), None
        try:
            connection.connect()
            super().give(key, connection)
        except OSError as error:
            connection.close()
            failure = error
        with self.changed:
            self.opening -= 1
            self.failure = failure
            self.changed.notify_all()


def _handler(host: str, connection: type, pool: dial.Pool) -> type[BaseHTTPRequestHandler]:
    turns = threading.BoundedSemaphore(REQUESTS)

    class Handler(BaseHTTPRequestHandler):
        def pass_on(self) -> None:
            # The body is read first: a caller still sending would miss an early answer.
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) or None
            if self.headers.get("Host") != host:
                self.fail(dial.OTHER_HOST)
                return
            timeout = float(self.headers.get(dial.TIMEOUT_HEADER) or OPEN_SECONDS)
            start = time.monotonic()
            headers = {name: value for name, value in self.headers.items() if name.lower() not in HOP_BY_HOP}
            if not turns.acquire(timeout=timeout):
                self.fail(f"no connection was free within {timeout:g}s")
                return
            try:
                # What is left of the caller's patience, which its turn may have used up.
                left = max(1.0, timeout - (time.monotonic() - start))
                status, reason, answered, content = pool.send(
                    (connection, host), lambda: connection(host, timeout=OPEN_SECONDS), self.command, self.path, body, headers, left)
            except (OSError, http.client.HTTPException) as error:
                self.fail(str(error) or type(error).__name__)
                return
            finally:
                turns.release()
            self.answer(status, reason, {name: value for name, value in answered.items() if name.lower() not in HOP_BY_HOP}, content)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = pass_on

        def fail(self, why: str) -> None:
            self.answer(502, None, {dial.FAILED_HEADER: " ".join(why.split()).encode("ascii", "replace").decode()}, b"")

        def answer(self, status: int, reason: str | None, headers: dict[str, str], content: bytes) -> None:
            self.send_response_only(status, reason)
            for name, value in {**headers, "Content-Length": str(len(content))}.items():
                self.send_header(name, value)
            with contextlib.suppress(ConnectionError):  # The command was stopped meanwhile.
                self.end_headers()
                self.wfile.write(content)

        def log_message(self, *args) -> None:
            pass

    return Handler


class Sharing:
    """Serves this process's connections to HOST on `path` until `stop`."""

    def __init__(self, host: str, path: Path | None = None, connection: type = dial._Connection):
        self.path = path or dial.shared_socket()
        self.server = None
        try:
            self.path.unlink(missing_ok=True)  # Left by a bridge that was killed; its lock is ours now.
            previous = os.umask(0o177)  # Before it exists: nobody else may ever open it.
            try:
                self.server = _Server(str(self.path), _handler(host, connection, Lines()))
            finally:
                os.umask(previous)
        except (OSError, TypeError) as error:  # Without it commands connect on their own.
            logger.warning("cannot share the relay connections with other commands: %s", error)
            return
        threading.Thread(target=self.server.serve_forever, name="relay-sharing", daemon=True).start()

    def stop(self) -> None:
        if self.server:
            self.path.unlink(missing_ok=True)
            self.server.shutdown()
            self.server.server_close()
