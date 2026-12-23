"""Short-lived, write-only uploads through the Worker's in-memory request queue.

Only the receiver's node token can poll the bytes. A public POST never names a
file. The authenticated bridge request supplies the digest before Git sees it.
"""

import base64
import hashlib
import json
import logging
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import expose, hubclient, remote

logger = logging.getLogger(__name__)
CHUNK = expose.BODY_LIMIT
WORKERS = 4
ATTEMPTS = 3
CHUNK_PATH = re.compile(r"/([0-9]{1,6})/([a-f0-9]{64})")
EXPOSURE = re.compile(r"[A-Za-z0-9_-]{43}")


def digest(file) -> str:
    file.seek(0)
    return hashlib.file_digest(file, "sha256").hexdigest()


def _upload(hub, ident: str, index: int, data: bytes) -> None:
    checksum = hashlib.sha256(data).hexdigest()
    for attempt in range(ATTEMPTS):
        try:
            ack = hub.upload("application/octet-stream", data, path=f"/x/{ident}/{index}/{checksum}",
                             timeout=30, authenticated=False)
            if ack.get("sha256") != checksum:
                raise remote.Refused(f"chunk {index} failed verification")
            return
        except (hubclient.HubUnavailable, hubclient.HubRefused) as error:
            if isinstance(error, hubclient.HubRefused) and error.status in (400, 403, 404, 413):
                raise remote.Refused(f"the box rejected chunk {index}: HTTP {error.status}") from None
            if attempt == ATTEMPTS - 1:
                raise remote.Unreachable(f"no receipt for chunk {index} after {ATTEMPTS} attempts") from None
            time.sleep(attempt + 1)


def upload(ident: str, file) -> None:
    """Bound memory to a few chunks, even for repositories with a long history."""
    if not EXPOSURE.fullmatch(ident):
        raise remote.Refused("invalid upload id")
    hub = remote._relay()
    file.seek(0)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        pending = []
        index = 0
        while data := file.read(CHUNK):
            pending.append(pool.submit(_upload, hub, ident, index, data))
            index += 1
            if len(pending) == WORKERS:
                pending.pop(0).result()
        for future in pending:
            future.result()


class Receiver(expose.Exposure):
    """The box itself answers uploads, without opening a listening socket."""

    def __init__(self):
        try:
            super().__init__(expose.relay(), 0)
        except expose.ExposeError as error:
            raise remote.Refused(str(error)) from None
        self.file = tempfile.TemporaryFile()
        self.lock = threading.Lock()
        self.sealed = False
        self.received = {}
        self.timer = None

    def begin(self, expire) -> str:
        try:
            self.open(expose.TTL_MAX)
        except (expose.ExposeError, hubclient.HubUnavailable) as error:
            self.file.close()
            raise remote.Refused(f"code transfer needs the Worker relay's /v1/exposures: {error}") from None
        self.timer = threading.Timer(expose.TTL_MAX, expire, args=(self.id,))
        self.timer.daemon = True
        self.timer.start()
        threading.Thread(target=self._serve, daemon=True).start()
        return self.id

    def _serve(self):
        try:
            self.serve(time.monotonic() + expose.TTL_MAX)
        except expose.ExposeError:
            if not self.stopping.is_set():
                logger.warning("the relay closed a code transfer")

    def accept(self, request: dict) -> dict:
        match = CHUNK_PATH.fullmatch(request["path"])
        if request["method"] != "POST" or not match:
            return {"status": 403}
        index, checksum = match.groups()
        data = base64.b64decode(request["body"], validate=True)
        if not 0 < len(data) <= CHUNK or hashlib.sha256(data).hexdigest() != checksum:
            return {"status": 400}
        with self.lock:
            if self.sealed:
                return {"status": 409}
            # Retrying a lost receipt writes the same range.
            self.file.seek(int(index) * CHUNK)
            self.file.write(data)
            self.received[int(index)] = len(data)
        receipt = json.dumps({"sha256": checksum}).encode()
        return {"status": 200, "body": base64.b64encode(receipt).decode()}

    def _answer(self, held: dict) -> None:
        try:
            self.hub.request("POST", f"/v1/exposures/{self.id}/responses/{held['rid']}", self.accept(held))
        except (hubclient.HubRefused, hubclient.HubUnavailable):
            logger.warning("code transfer receipt lost")

    def verified(self, expected: str):
        with self.lock:
            self.sealed = True
            if self.file.seek(0, 2) != sum(self.received.values()):
                raise remote.Refused("incomplete code transfer")
            if digest(self.file) != expected:
                raise remote.Refused("code transfer failed SHA-256 verification")
            self.file.seek(0)
            return self.file

    def close(self):
        if self.timer:
            self.timer.cancel()
        self.stop()
        with self.lock:
            self.sealed = True
            self.file.close()
        super().close()
