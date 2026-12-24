"""The local web page of `one-conv live swarm-view`: a server on the loopback interface.

A background thread rebuilds the views while a page is open and rests once the last one closes,
so a request only ever serves the latest snapshot. The page shows private transcripts, so the
server refuses any Host that is not the loopback address it listens on: a website that points
its own name at 127.0.0.1 (DNS rebinding) gets nothing. It changes only one thing, and only when
its own page asks: it pauses, resumes or stops a swarm.
"""

import base64
import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from .. import board
from . import names, router, spawn, swarm_control
from .swarm_archive import Archive
from .swarm_history import History
from .swarm_view import TOPIC, World, build, nest, newest_first, summary, swarm_ids

logger = logging.getLogger(__name__)

PAGE = Path(__file__).with_name("swarm_web.html")
REFRESH_SECONDS = 3
# Listing processes and asking the relay cost more than reading transcripts, and change less.
SLOW_SECONDS = 6
# A page polls every few seconds; past this silence nobody is looking.
IDLE_SECONDS = 20
# How long a whole reading waits for the other machines' transcripts, and how often it files what came.
WHOLE_SECONDS = 300
# Some machines lose one connection in ten, so a failed read is tried again this long before it counts.
RETRY_SECONDS = 60
ARRIVAL_SECONDS = 0.5
NOTES = 500
SCRIPT = re.compile(rb"<script>(.*?)</script>", re.DOTALL)
ACTION_ROUTE = re.compile(r"/api/swarms/([0-9a-f]{6})/(pause|resume|stop)")
FILE_ROUTE = re.compile(r"/files/(swarm-[0-9a-f]{6})/([0-9a-f]{32})")


class Source:
    """Reads the machine and the relay into a World, keeping what has not changed."""

    def __init__(self, turns: Callable[[str], list | None], archive: Archive | None = None):
        self.archive = archive or Archive()
        self.world = World(History(turns, self.archive))
        self.board_error = self.notes_error = ""
        self._slow_at = float("-inf")
        self._read_posts: dict[str, tuple] = {}

    def refresh(self) -> World:
        self.world.history.index()
        self.archive.refresh()
        self.world.registry = spawn.load_registry()
        self.world.names = {address: name for name, address in names.names().items()}
        if time.monotonic() - self._slow_at >= SLOW_SECONDS:
            # Each waits on a subprocess or the relay, so they wait together.
            with ThreadPoolExecutor() as pool:
                live, remote = pool.submit(router.list_all), pool.submit(router.remote_sessions)
                relay = [pool.submit(self._refresh_board), pool.submit(self._refresh_notes),
                         pool.submit(self.archive.list_changes)]
                for call in relay:
                    call.result()
            self.world.node = self.archive.node = router.node_name() or ""
            self.world.live = {session.address: session for session in live.result()}
            self.world.remote = {self.world.local(row["address"]): row for row in remote.result()}
            self._slow_at = time.monotonic()
        return self.world

    def gaps(self) -> dict:
        """What the last build lacks: a view is whole when `loading` is 0 and nothing failed."""
        return {"loading": self.archive.arriving, "archive_error": self.archive.error, "board_error": self.board_error,
                "notes_error": self.notes_error}

    def look_again(self) -> None:
        """List the sessions at the next refresh, because their status just changed."""
        self._slow_at = float("-inf")

    def _refresh_board(self) -> None:
        """The swarms' topics and posts; a relay that does not answer leaves the last copy in place."""
        try:
            rows = {row["topic"]: row for row in board.topics(board.USER) if TOPIC.fullmatch(row["topic"])}
            versions = {topic: (row["posts"], row["last"], row["last_post"]) for topic, row in rows.items()}
            changed = [topic for topic, version in versions.items() if self._read_posts.get(topic) != version]
            with ThreadPoolExecutor(max_workers=6) as pool:
                for topic, posts in zip(changed, pool.map(board.read_all, changed), strict=True):
                    self.world.posts[topic], self._read_posts[topic] = posts, versions[topic]
            self.world.topics, self.board_error = rows, ""
        except board.BoardError as error:
            self.board_error = str(error)

    def _refresh_notes(self) -> None:
        try:
            self.world.notes = router.latest_notes(limit=NOTES)["messages"]
            self.notes_error = ""
        except router.LiveError as error:
            self.notes_error = str(error)


class Snapshots:
    """The latest view of every swarm, rebuilt in the background while somebody looks."""

    def __init__(self, source: Source):
        self.source = source
        # Replaced together, so a view never passes for whole because its last piece came after it was built.
        self.latest: tuple[dict[str, dict], dict] = {}, source.gaps()
        self._ready = threading.Event()
        self._wake = threading.Event()
        self._seen = 0.0

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            self._wake.wait()
            if time.monotonic() - self._seen > IDLE_SECONDS:
                # What was built may be hours old by the next visit, which waits for a new one.
                self._ready.clear()
                self._wake.clear()
                if time.monotonic() - self._seen <= IDLE_SECONDS:  # A visit landed between the check and the clear.
                    self._wake.set()
                continue
            try:
                self.rebuild()
            except Exception:  # One bad read must not freeze the page on its last snapshot.
                logger.exception("cannot rebuild the swarms; trying again")
            self._ready.set()
            time.sleep(REFRESH_SECONDS)

    def rebuild(self) -> None:
        world = self.source.refresh()
        views = {swarm_id: build(swarm_id, world) for swarm_id in swarm_ids(world)}
        nest(views)
        self.latest = views, self.source.gaps()

    def look(self) -> tuple[dict[str, dict], dict]:
        """The views and their gaps, waiting for the first ones after a pause."""
        self._seen = time.monotonic()
        self._wake.set()
        self._ready.wait(timeout=60)
        return self.latest


def _add(views: dict[str, dict], swarm_id: str, world: World) -> None:
    """Adds a swarm's view and those of the swarms started below it."""
    if swarm_id not in views:
        views[swarm_id] = build(swarm_id, world)
        for child in views[swarm_id]["subswarms"]:
            _add(views, child, world)


def read_whole(source: Source, swarm_id: str = "") -> tuple[dict[str, dict], dict]:
    """The views and their gaps once every machine's transcripts have arrived, or as much as came in time.

    What arrives names more sessions to read, so only a build that asks for nothing new is whole.
    With `swarm_id`, reads that swarm and those below it alone; no view when there is no such swarm.
    """
    start = time.monotonic()
    while True:
        world = source.refresh()
        known = swarm_ids(world)
        views = {}
        for each in [swarm_id] if swarm_id in known else [] if swarm_id else known:
            _add(views, each, world)
        gaps = source.gaps()
        if gaps["board_error"] == board.NO_RELAY:  # Then there is no board to miss.
            gaps["board_error"] = ""
        if time.monotonic() - start >= (WHOLE_SECONDS if gaps["loading"] else RETRY_SECONDS) or not any(gaps.values()):
            nest(views)
            return views, gaps
        if any(gaps[key] for key in gaps if key != "loading"):
            source.look_again()
        time.sleep(ARRIVAL_SECONDS)


def content_policy(page: bytes) -> str:
    """Runs the page's own script and nothing else, so no text an agent wrote can."""
    digest = base64.b64encode(hashlib.sha256(SCRIPT.search(page)[1]).digest()).decode()
    return (f"default-src 'none'; script-src 'sha256-{digest}'; style-src 'unsafe-inline'; connect-src 'self'; "
            "img-src data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


def make_server(snapshots: Snapshots, port: int) -> ThreadingHTTPServer:
    """The server, bound to 127.0.0.1:`port` (0 picks a free one) and not yet serving."""
    page = PAGE.read_bytes()
    policy = content_policy(page)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def is_ours(self) -> bool:
            """Whether the request names this server's own address; answers it when not."""
            listening = self.server.server_address[1]
            if self.headers.get("Host") in (f"127.0.0.1:{listening}", f"localhost:{listening}"):
                return True
            self.answer(403, b"This page answers only on 127.0.0.1.", "text/plain")
            return False

        def do_POST(self):
            # Nothing reads a body, and what is left of one would be taken for the next request.
            self.close_connection = True
            if not self.is_ours():
                return
            # A browser names the page that asks, so another website cannot act on a swarm.
            if self.headers.get("Origin") != f"http://{self.headers['Host']}":
                self.answer(403, b"Only this server's own page may do that.", "text/plain")
                return
            if not (found := ACTION_ROUTE.fullmatch(urlsplit(self.path).path)):
                self.answer(404, b"Not found.", "text/plain")
                return
            swarm_id, action = found.groups()
            try:
                done = swarm_control.act(swarm_control.KINDS[action], swarm_id)
            except (RuntimeError, OSError, ValueError) as error:
                logger.exception("cannot %s swarm %s", action, swarm_id)
                self.answer(500, str(error).encode(), "text/plain; charset=utf-8")
                return
            snapshots.source.look_again()
            self.json({"agents": sum(bool(item.get("was_running")) for item in done.agents),
                       "failed": [f"{node}: {why}" for (node, _), why in done.failed.items()]})

        def do_GET(self):
            if not self.is_ours():
                return
            path = urlsplit(self.path).path
            if path == "/":
                self.answer(200, page, "text/html; charset=utf-8")
            elif path == "/api/swarms":
                views, gaps = snapshots.look()
                self.json({"swarms": [summary(view) for view in newest_first(views.values())], **gaps})
            elif path.startswith("/api/swarms/"):
                views, gaps = snapshots.look()
                view = views.get(unquote(path.removeprefix("/api/swarms/")))
                self.json({**view, **gaps}) if view else self.answer(404, b"No such swarm.", "text/plain")
            elif found := FILE_ROUTE.fullmatch(path):
                self.file(*found.groups())
            else:
                self.answer(404, b"Not found.", "text/plain")

        def file(self, topic: str, file_id: str) -> None:
            try:
                meta, data = board.get_file(topic, file_id)
            except board.BoardError as error:
                self.answer(404, str(error).encode(), "text/plain; charset=utf-8")
                return
            # Always a download: a file an agent posted must not run as a page of this origin.
            self.answer(200, data, "application/octet-stream",
                        {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(meta['name'], safe='')}"})

        def json(self, body: dict) -> None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8", "replace")
            tag = f'"{hashlib.sha256(data).hexdigest()[:32]}"'
            if self.headers.get("If-None-Match") == tag:
                self.answer(304, b"", "application/json", {"ETag": tag})
            else:
                self.answer(200, data, "application/json; charset=utf-8", {"ETag": tag})

        def answer(self, status: int, data: bytes, kind: str, headers: dict | None = None) -> None:
            self.send_response(status)
            for key, value in {"Content-Type": kind, "Content-Length": str(len(data)), "Cache-Control": "no-cache",
                               "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                               "Content-Security-Policy": policy, **(headers or {})}.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format, *args):
            logger.debug(format, *args)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
