"""What agents told each other, read from the receivers' own transcripts.

A delivered message leaves its body in one place: the receiver's transcript, as a user turn that
opens with the `<one-conv-message>` envelope. Reading that turn gives the sender, the id and the
text for every harness, and the first prompt of a session tells which swarm or which agent
started it. Only turns that open with an envelope count: an agent quoting someone else's thread
does not make it the receiver.

claude, codex and omp transcripts are append-only JSONL files, read incrementally so a long
session costs only its new lines. cursor and agy go through the CLI's own readers.

The files on this machine come first. A session of another machine, or one whose file is gone,
is read from the relay's archive (see swarm_archive.py), where its addresses are relative to the
machine it ran on.
"""

import html
import json
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .. import rollout
from . import claude, codex, omp, router, spawn, spent
from .model import parse_address
from .swarm import BriefFacts, read_brief
from .swarm_usage import Usage, merged

if TYPE_CHECKING:
    from .swarm_archive import Archive

ENVELOPE = re.compile(r"<one-conv-message ([^>]*)>\n(.*?)\n</one-conv-message>", re.DOTALL)
# Claude Code introduces an idle session's message with a line of its own.
OPENS_WITH_ENVELOPE = re.compile(r"\s*(?:Another Claude session sent [^\n]*\n\s*)?<one-conv-message ")
ATTRIBUTE = re.compile(r'([a-z-]+)="([^"]*)"')
ESCAPED_TAG = re.compile(r"&lt;(\s*/?\s*one-conv-message)", re.IGNORECASE)
# Opening on the literal colon keeps this fast over megabytes; the harness before it is checked per match.
SESSION = re.compile(rb":[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
HARNESS = re.compile(rb"(?:[a-z0-9][a-z0-9-]{0,31}/)?(?:claude|codex|omp|cursor|agy)\Z")
# The longest `NODE/harness` that can stand before that colon.
HARNESS_BYTES = 39
MODEL = re.compile(rb'"model":"([^"\\<]+)"')
# Models a harness calls for itself, next to the one the agent runs on.
SIDE_MODELS = {"codex-auto-review"}
# A session's first prompt sits after its harness preamble, well within this many bytes.
HEAD_BYTES = 2_000_000
# Where Claude Code keeps the transcripts of a session's subagents, from the folder named after the session.
SUBAGENTS = "subagents/**/*.jsonl"
# A transcript written to this recently may still be waiting for its first prompt.
YOUNG_SECONDS = 600


@dataclass(frozen=True)
class Message:
    id: str
    sender: str
    receiver: str
    at: float
    text: str
    # What the sender was called when it sent this: its title, and the @name it had claimed.
    sender_title: str = ""
    sender_handle: str = ""
    # "expected", "none" (closes the exchange), "inline", or "fyi" (left in the feed, woke nobody).
    reply: str = "expected"


@dataclass(frozen=True)
class Brief:
    """How a session was started: as a swarm member (`swarm` set), or by one agent (`by`)."""

    text: str
    by: str
    swarm: BriefFacts | None = None


def epoch(stamp: str) -> float:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except (TypeError, ValueError):
        return 0.0


def on_node(address: str, node: str) -> str:
    """An address as `node` wrote it, made absolute; `node` is "" for this machine, whose addresses stay bare."""
    return f"{node}/{address}" if node and parse_address(address)[0] else address


def messages_in(text: str, receiver: str, at: float) -> Iterator[Message]:
    """The messages a user turn delivers; none when it only quotes an envelope."""
    if not OPENS_WITH_ENVELOPE.match(text):
        return
    for attributes, body in ENVELOPE.findall(text):
        facts = {key: html.unescape(value) for key, value in ATTRIBUTE.findall(attributes)}
        sender = on_node(facts.get("from", ""), receiver.rpartition("/")[0])
        yield Message(facts.get("id", ""), sender, receiver, at, ESCAPED_TAG.sub(r"<\1", body),
                      facts.get("from-name", ""), facts.get("from-handle", ""), facts.get("reply", "expected"))


def brief_in(text: str, node: str = "") -> Brief | None:
    """The brief a first prompt carries, or None for a prompt a person typed; `node` is where it was read."""
    if facts := read_brief(text):
        initiator = on_node(facts.initiator, node)
        return Brief(text, initiator, replace(facts, initiator=initiator))
    if by := spawn.started_by(text):
        return Brief(text, on_node(by, node))
    return None


def _texts(content) -> list[str]:
    if isinstance(content, str):
        return [content]
    return [block["text"] for block in content or () if isinstance(block, dict)
            and block.get("type") in ("text", "input_text") and isinstance(block.get("text"), str)]


def user_texts(harness: str, event: dict) -> list[str]:
    """The text one transcript line puts in front of the agent as a user turn; tool output is not one."""
    kind = event.get("type")
    if harness == "claude":
        if kind == "queue-operation" and event.get("operation") == "enqueue":
            return _texts(event.get("content"))
        if kind == "attachment":
            return _texts((event.get("attachment") or {}).get("prompt"))
        return _texts((event.get("message") or {}).get("content")) if kind == "user" else []
    if harness == "codex":
        payload = event.get("payload") or {}
        is_user = kind == "response_item" and payload.get("type") == "message" and payload.get("role") == "user"
        return _texts(payload.get("content")) if is_user else []
    message = event.get("message") or {}
    return _texts(message.get("content")) if kind == "message" and message.get("role") == "user" else []


def addresses_in(data: bytes) -> set[str]:
    """Every full session address the bytes mention, with its node when it has one."""
    found = set()
    for match in SESSION.finditer(data):
        if harness := HARNESS.search(data[max(0, match.start() - HARNESS_BYTES):match.start()]):
            found.add((harness[0] + match[0]).decode())
    return found


@dataclass
class Transcript:
    """What one session received, said about itself, and which addresses it ever saw."""

    address: str
    messages: dict[str, Message] = field(default_factory=dict)
    brief: Brief | None = None
    mentions: set[str] = field(default_factory=set)
    models: Counter = field(default_factory=Counter)
    first_at: float = 0.0
    last_at: float = 0.0
    # Its own calls under "", and each subagent's under the name of its file.
    usages: dict[str, Usage] = field(default_factory=dict)

    @property
    def harness(self) -> str:
        return self.address.rpartition("/")[2].partition(":")[0]

    def usage(self, name: str = "") -> Usage:
        return self.usages.setdefault(name, Usage(self.harness))

    @property
    def tokens(self) -> dict[str, dict[str, int]]:
        """Tokens by model, subagents included; empty when the harness records none."""
        return merged(self.usages.values())

    @property
    def node(self) -> str:
        """The machine the session ran on; empty for this one."""
        return self.address.rpartition("/")[0]

    @property
    def model(self) -> str:
        return next((name for name, _ in self.models.most_common() if name not in SIDE_MODELS), "")

    def take(self, text: str, at: float) -> None:
        """Files a user turn; a message a harness records several times keeps its first time."""
        if self.brief is None:
            self.brief = brief_in(text, self.node)
        for message in messages_in(text, self.address, at):
            self.messages.setdefault(message.id, message)


# Lines worth parsing: a delivered message, or a brief.
BRIEF_MARKERS = (b"you are member ", b"You were started by ")
MARKERS = (b"<one-conv-message ", *BRIEF_MARKERS)


class JsonlTranscript(Transcript):
    """A transcript file, read from where the last refresh stopped; without a path it is only fed."""

    def __init__(self, address: str, path: Path | None = None):
        super().__init__(address)
        self.path = path
        self.offset = 0
        self._sides: dict[Path, int] = {}

    def refresh(self) -> None:
        self._refresh_main()
        if self.path:
            for side in self.path.with_suffix("").glob(SUBAGENTS):
                self._refresh_side(side)

    def _refresh_side(self, path: Path) -> None:
        offset = self._sides.get(path, 0)
        try:
            if path.stat().st_size == offset:
                return
            with path.open("rb") as handle:
                handle.seek(offset)
                chunk = handle.read()
        except OSError:
            return
        chunk = chunk[:chunk.rfind(b"\n") + 1]
        self.usage(path.name).feed(chunk.splitlines())
        self._sides[path] = offset + len(chunk)

    def _refresh_main(self) -> None:
        if self.offset and rollout.is_compressed(self.path):
            return  # Codex never appends to a compressed file, and `offset` counts uncompressed bytes.
        try:
            size = self.path.stat().st_size
            if size < self.offset:  # Rewritten in place: what was read no longer describes it.
                self.__init__(self.address, self.path)
            if size == self.offset:
                return
            with rollout.open_transcript(self.path) as handle:
                handle.seek(self.offset)
                chunk = handle.read()
        except OSError:
            return
        # A line still being written is left for the next refresh.
        self.feed(chunk[:chunk.rfind(b"\n") + 1])

    def feed(self, chunk: bytes) -> None:
        self.offset += len(chunk)
        self.mentions |= {on_node(address, self.node) for address in addresses_in(chunk)}
        self.models.update(name.decode("utf-8", "replace") for name in MODEL.findall(chunk))
        lines = chunk.splitlines()
        self.usage().feed(lines)
        self.first_at = self.first_at or next(_stamps(lines), 0.0)
        self.last_at = next(_stamps(reversed(lines)), self.last_at)
        for line in lines:
            if any(marker in line for marker in MARKERS) and (event := _event(line)):
                for text in user_texts(self.harness, event):
                    self.take(text, epoch(event.get("timestamp", "")))


def tokens_of(address: str) -> dict[str, dict[str, int]]:
    """Tokens by model of a session of this machine, its subagents included; empty when nothing records them."""
    path = spent.transcript(address)
    if path is None:
        return {}
    usages = []
    for part in [path, *path.with_suffix("").glob(SUBAGENTS)]:
        usages.append(Usage(address.partition(":")[0]))
        try:
            with rollout.open_transcript(part) as handle:
                usages[-1].feed(handle)
        except OSError:
            continue
    return merged(usages)


def _event(line: bytes) -> dict | None:
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def _stamps(lines) -> Iterator[float]:
    for line in lines:
        event = _event(line)
        if event and (at := epoch(event.get("timestamp", ""))):
            yield at


class TurnsTranscript(Transcript):
    """A cursor or agy session, read whole through the CLI's reader."""

    def refresh_from(self, turns: list) -> None:
        for turn in turns:
            at = epoch(turn.ts)
            self.first_at = self.first_at or at
            self.last_at = at or self.last_at
            for block in turn.blocks:
                if turn.role == "user" and block.get("type") == "text":
                    self.take(block.get("text") or "", at)
                self.mentions |= {on_node(address, self.node) for address in addresses_in(json.dumps(block).encode())}


class History:
    """Every transcript, by address, read once and then followed.

    `turns(address)` reads a cursor or agy session of this machine, or returns None when it has no
    transcript. `archive` holds the sessions of every other machine.
    """

    def __init__(self, turns: Callable[[str], list | None], archive: "Archive | None" = None):
        self._turns = turns
        self.archive = archive
        self._files: dict[str, Path] = {}
        self._open: dict[str, Transcript] = {}
        self._briefs: dict[str, Brief | None] = {}
        self._final: set[str] = set()

    def index(self) -> None:
        """Finds the transcript files written since the last call."""
        found = [("claude", (claude.claude_home() / "projects").glob("*/*.jsonl")),
                 ("codex", rollout.find(codex.codex_home() / "sessions")),
                 ("codex", rollout.find(codex.codex_home() / "archived_sessions")),
                 ("omp", (omp.omp_home() / "agent" / "sessions").glob("*/*.jsonl"))]
        for harness, paths in found:
            for path in paths:
                # codex and omp prefix the session id with its start time.
                self._files[f"{harness}:{rollout.plain_path(path).stem[-36:]}"] = path

    def address(self, address: str) -> str:
        """The one address of a session, however it was written: bare when it is this machine's, else with its node."""
        session = address.rpartition("/")[2]
        if session in self._files:
            return session
        return (self.archive.address(session) if self.archive else "") or address

    def knows(self, address: str) -> bool:
        """Whether a transcript exists, read already or not."""
        return address in self._files or address in self._open or bool(self.archive and self.archive.knows(address))

    def transcript(self, address: str, live: bool = True, fetch: bool = True) -> Transcript | None:
        """The session's transcript: up to date from this machine, else what the archive has sent so far.

        `fetch` off takes only what is there, for a session whose messages nobody asked for.
        """
        found = self._local(address, live)
        return found if found or not self.archive else self.archive.transcript(address, fetch)

    def _local(self, address: str, live: bool) -> Transcript | None:
        harness, _ = parse_address(address)
        if harness in ("claude", "codex", "omp"):
            path = self._files.get(address)
            if path is None:
                return None
            found = self._open.get(address)
            if found is None or found.path != path:  # Codex compresses an idle transcript and restores a resumed one.
                found = self._open[address] = JsonlTranscript(address, path)
            found.refresh()
            return found
        if harness is None or address in self._final:
            return self._open.get(address)
        turns = self._turns(address)
        if turns is None:
            return None
        found = TurnsTranscript(address)
        found.refresh_from(turns)
        self._open[address] = found
        if not live:  # An ended session's store no longer changes; parsing it again would cost each refresh.
            self._final.add(address)
        return found

    def notices(self, address: str) -> list[Message]:
        """The `--fyi` messages a session was left; they never enter its transcript."""
        try:
            return notices_in(router.fyi_inbox(address).read_text(), address)
        except (OSError, router.LiveError):
            return notices_in(self.archive.inbox(address), address) if self.archive else []

    def brief(self, address: str) -> Brief | None:
        """How a session was started, from the head of its transcript only."""
        if address in self._open:
            return self._open[address].brief
        if address in self._briefs:
            return self._briefs[address]
        path = self._files.get(address)
        if path is None:
            found = self._local(address, True) if parse_address(address)[0] in ("cursor", "agy") else None
            if found:
                return found.brief
            return self.archive.brief(address) if self.archive else None
        try:
            with rollout.open_transcript(path) as handle:
                found, read = head_brief(address, handle)
        except OSError:
            return None
        # A session too young for its first prompt is asked again; past that, how it started never changes.
        if found or read >= HEAD_BYTES or time.time() - path.stat().st_mtime > YOUNG_SECONDS:
            self._briefs[address] = found
        return found


def head_brief(address: str, lines: Iterable[bytes]) -> tuple[Brief | None, int]:
    """The brief near the top of a transcript's lines, and how many bytes were read to find it."""
    node, _, session = address.rpartition("/")
    harness, read = session.partition(":")[0], 0
    for line in lines:
        read += len(line)
        if any(marker in line for marker in BRIEF_MARKERS) and (event := _event(line)):
            for text in user_texts(harness, event):
                if brief := brief_in(text, node):
                    return brief, read
        if read >= HEAD_BYTES:
            break
    return None, read


def notices_in(inbox: str, address: str) -> list[Message]:
    """The messages of a session's `--fyi` inbox file."""
    node, found = address.rpartition("/")[0], []
    for row in filter(None, map(_event, inbox.encode().splitlines())):
        for attributes, body in ENVELOPE.findall(row.get("text") or ""):
            facts = {key: html.unescape(value) for key, value in ATTRIBUTE.findall(attributes)}
            found.append(Message(facts.get("id") or row.get("id", ""), on_node(row.get("from", ""), node), address,
                                 float(row.get("at") or 0), ESCAPED_TAG.sub(r"<\1", body),
                                 facts.get("from-name", ""), facts.get("from-handle", ""), "fyi"))
    return found
