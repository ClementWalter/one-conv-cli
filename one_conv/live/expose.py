"""`one-conv live expose PORT`: serve a local HTTP server at a public HTTPS URL on the relay.

The relay holds each browser request to `https://<relay>/x/<id>/...`; this node fetches it
over a long-poll on its own token (outbound HTTPS only, through HTTPS_PROXY when set),
forwards it to 127.0.0.1:PORT and posts the answer back. Nothing listens for inbound
connections, so it works from a machine whose only way out is an HTTPS proxy, such as a
Claude Code cloud VM, where cloudflared cannot reach Cloudflare's tunnel port 7844.

Bodies cross the relay in memory only. The exposure is deleted on exit, and the relay drops
it by itself at its expiry (at most 15 minutes) or a minute after this node stops polling.
"""

import base64
import datetime as dt
import http.client
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import hubclient

logger = logging.getLogger(__name__)

# The relay's own caps (relay-worker/src/exposures.ts).
TTL_MAX = 15 * 60
BODY_LIMIT = 1024 * 1024
POLL_WAIT = 20
# A poll waits POLL_WAIT on the relay; the socket allows for a slow proxy on top.
POLL_TIMEOUT = POLL_WAIT + 20
# The relay gives up on an answer after 25 s; the local server gets a little less.
LOCAL_TIMEOUT = 20
WORKERS = 8
# After a failed poll, wait this long before the next, well inside the relay's 60 s lease.
RETRY_DELAY = 3
HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-connection"}


class ExposeError(Exception):
    """The exposure could not be made, or the relay took it down."""


def local_location(value: str, port: int) -> str:
    """A redirect to the local server itself, made path-absolute so the relay keeps it under the exposure."""
    match = re.match(rf"^https?://(127\.0\.0\.1|localhost|\[::1\]):{port}(?=/|$)", value)
    if not match:
        return value
    return value[match.end():] or "/"


def forward(port: int, held: dict) -> dict:
    """Send one held browser request to 127.0.0.1:PORT; the answer as the relay takes it."""
    body = base64.b64decode(held.get("body") or "")
    headers = {name: value for name, value in held.get("headers") or [] if name.lower() not in HOP_BY_HOP}
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=LOCAL_TIMEOUT)
    try:
        connection.request(held["method"], held["path"], body=body or None, headers=headers)
        response = connection.getresponse()
        data = response.read(BODY_LIMIT + 1)
        if len(data) > BODY_LIMIT:
            return _plain(502, f"the local server's answer is over {BODY_LIMIT} bytes")
        kept = [(name, local_location(value, port) if name.lower() == "location" else value)
                for name, value in response.getheaders() if name.lower() not in HOP_BY_HOP]
        return {"status": response.status, "headers": kept, "body": base64.b64encode(data).decode()}
    except (OSError, http.client.HTTPException) as error:
        logger.warning("127.0.0.1:%s did not answer %s %s: %s", port, held.get("method"), _path_only(held), error)
        return _plain(502, "the exposed local server did not answer")
    finally:
        connection.close()


def _plain(status: int, message: str) -> dict:
    return {"status": status, "headers": [("Content-Type", "text/plain; charset=utf-8")],
            "body": base64.b64encode(message.encode()).decode()}


def _path_only(held: dict) -> str:
    """The request path without its query, which may carry secrets, for a log line."""
    return str(held.get("path", "")).partition("?")[0]


class Exposure:
    """One exposure of 127.0.0.1:PORT on HUB, from `open` until `close`."""

    def __init__(self, hub: hubclient.HubClient, port: int):
        self.hub, self.port = hub, port
        self.id: str | None = None
        self.url: str | None = None
        self.expires: float = 0.0
        self.stopping = threading.Event()

    def open(self, ttl: float) -> str:
        """Create the exposure on the relay; its public URL."""
        try:
            made = self.hub.request("POST", "/v1/exposures", {"ttl": ttl})
        except hubclient.HubRefused as error:
            if error.status == 404:
                raise ExposeError("this relay has no /v1/exposures: deploy relay-worker (npx wrangler deploy)") from None
            raise ExposeError(str(error)) from None
        except hubclient.HubUnavailable as error:
            raise ExposeError(str(error)) from None
        self.id, self.expires = made["id"], float(made["expires"])
        self.url = self.hub.url + made["path"]
        return self.url

    @property
    def expires_at(self) -> str:
        return dt.datetime.fromtimestamp(self.expires, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def serve(self, deadline: float) -> None:
        """Answer browser requests until `deadline` (time.monotonic), `stop`, or the relay drops the exposure."""
        with ThreadPoolExecutor(WORKERS) as pool:
            while not self.stopping.is_set() and time.monotonic() < deadline:
                try:
                    held = self.hub.request("GET", f"/v1/exposures/{self.id}/requests?wait={POLL_WAIT}")
                except hubclient.HubRefused as error:
                    if error.status == 404:
                        raise ExposeError("the relay closed this exposure (expired, or not polled for a minute)") from None
                    logger.warning("relay refused a poll: %s", error)
                    self.stopping.wait(RETRY_DELAY)
                    continue
                except hubclient.HubUnavailable as error:
                    logger.warning("%s; retrying", error)
                    self.stopping.wait(RETRY_DELAY)
                    continue
                for request in held.get("requests") or []:
                    pool.submit(self._answer, request)

    def _answer(self, held: dict) -> None:
        reply = forward(self.port, held)
        try:
            self.hub.request("POST", f"/v1/exposures/{self.id}/responses/{held['rid']}", reply)
        except (hubclient.HubRefused, hubclient.HubUnavailable) as error:
            logger.warning("answer to %s %s not delivered: %s", held.get("method"), _path_only(held), error)

    def stop(self) -> None:
        self.stopping.set()

    def close(self) -> None:
        """Delete the exposure; the relay drops it by itself anyway, so a failure only logs."""
        if self.id is None:
            return
        try:
            self.hub.request("DELETE", f"/v1/exposures/{self.id}")
        except hubclient.HubRefused as error:
            if error.status != 404:
                logger.warning("could not remove the exposure: %s", error)
        except hubclient.HubUnavailable as error:
            logger.warning("could not remove the exposure (the relay drops it within a minute): %s", error)
        self.id = None


def relay() -> hubclient.HubClient:
    """This machine's relay, reached through HTTPS_PROXY when one is set."""
    try:
        hub = hubclient.configured(timeout=POLL_TIMEOUT, env_proxy=True)
    except hubclient.HubRefused as error:
        raise ExposeError(str(error)) from None
    if hub is None:
        raise ExposeError("no relay configured: run `one-conv live join` with an invite, or set "
                          "ONE_CONV_HUB_URL and ONE_CONV_HUB_TOKEN")
    return hub
