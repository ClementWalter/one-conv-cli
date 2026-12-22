"""What agents on this machine told each other, read from the receivers' own transcripts.

A delivered message leaves its body in one place: the receiver's transcript, as a user turn that
opens with the `<one-conv-message>` envelope. Reading that turn gives the sender, the id and the
text for every harness, and the first prompt of a session tells which swarm or which agent
started it. Only turns that open with an envelope count: an agent quoting someone else's thread
does not make it the receiver.

claude, codex and omp transcripts are append-only JSONL files, read incrementally so a long
session costs only its new lines. cursor and agy go through the CLI's own readers.
"""

import html
import json
import re
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import claude, codex, omp, router, spawn
from .model import parse_address
from .swarm import BriefFacts, read_brief

ENVELOPE = re.compile(r"<one-conv-message ([^>]*)>\n(.*?)\n</one-conv-message>", re.DOTALL)
# Claude Code introduces an idle session's message with a line of its own.
OPENS_WITH_ENVELOPE = re.compile(r"\s*(?:Another Claude session sent [^\n]*\n\s*)?<one-conv-message ")
ATTRIBUTE = re.compile(r'([a-z-]+)="([^"]*)"')
ESCAPED_TAG = re.compile(r"&lt;(\s*/?\s*one-conv-message)", re.IGNORECASE)
# Opening on the literal colon keeps this fast over megabytes; the harness before it is checked per match.
SESSION = re.compile(rb":[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
HARNESS = re.compile(rb"(?:claude|codex|omp|cursor|agy)\Z")
MODEL = re.compile(rb'"model":"([^"\\<]+)"')
# Models a harness calls for itself, next to the one the agent runs on.
SIDE_MODELS = {"codex-auto-review"}
# A session's first prompt sits after its harness preamble, well within this many bytes.
HEAD_BYTES = 2_000_000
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


def messages_in(text: str, receiver: str, at: float) -> Iterator[Message]:
    """The messages a user turn delivers; none when it only quotes an envelope."""
    if not OPENS_WITH_ENVELOPE.match(text):
        return
    for attributes, body in ENVELOPE.findall(text):
        facts = {key: html.unescape(value) for key, value in ATTRIBUTE.findall(attributes)}
        yield Message(facts.get("id", ""), facts.get("from", ""), receiver, at, ESCAPED_TAG.sub(r"<\1", body),
                      facts.get("from-name", ""), facts.get("from-handle", ""), facts.get("reply", "expected"))


def brief_in(text: str) -> Brief | None:
    """The brief a first prompt carries, or None for a prompt a person typed."""
    if facts := read_brief(text):
        return Brief(text, facts.initiator, facts)
    if by := spawn.started_by(text):
        return Brief(text, by)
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
    """Every full session address the bytes mention."""
    found = set()
    for match in SESSION.finditer(data):
        if harness := HARNESS.search(data[max(0, match.start() - 6):match.start()]):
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

    @property
    def model(self) -> str:
        return next((name for name, _ in self.models.most_common() if name not in SIDE_MODELS), "")

    def take(self, text: str, at: float) -> None:
        """Files a user turn; a message a harness records several times keeps its first time."""
        if self.brief is None:
            self.brief = brief_in(text)
        for message in messages_in(text, self.address, at):
            self.messages.setdefault(message.id, message)


# Lines worth parsing: a delivered message, or a brief.
BRIEF_MARKERS = (b"you are member ", b"You were started by ")
MARKERS = (b"<one-conv-message ", *BRIEF_MARKERS)


class JsonlTranscript(Transcript):
    """A transcript file, read from where the last refresh stopped."""

    def __init__(self, address: str, path: Path):
        super().__init__(address)
        self.path = path
        self.offset = 0

    def refresh(self) -> None:
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if size < self.offset:  # Rewritten in place: what was read no longer describes it.
            self.__init__(self.address, self.path)
        if size == self.offset:
            return
        with self.path.open("rb") as handle:
            handle.seek(self.offset)
            chunk = handle.read()
        # A line still being written is left for the next refresh.
        self.feed(chunk[:chunk.rfind(b"\n") + 1])

    def feed(self, chunk: bytes) -> None:
        self.offset += len(chunk)
        harness = self.address.partition(":")[0]
        self.mentions |= addresses_in(chunk)
        self.models.update(name.decode("utf-8", "replace") for name in MODEL.findall(chunk))
        lines = chunk.splitlines()
        self.first_at = self.first_at or next(_stamps(lines), 0.0)
        self.last_at = next(_stamps(reversed(lines)), self.last_at)
        for line in lines:
            if any(marker in line for marker in MARKERS) and (event := _event(line)):
                for text in user_texts(harness, event):
                    self.take(text, epoch(event.get("timestamp", "")))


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
                self.mentions |= addresses_in(json.dumps(block).encode())


class History:
    """Every transcript on this machine, by address, read once and then followed.

    `turns(address)` reads a cursor or agy session, or returns None when it has no transcript.
    """

    def __init__(self, turns: Callable[[str], list | None]):
        self._turns = turns
        self._files: dict[str, Path] = {}
        self._open: dict[str, Transcript] = {}
        self._briefs: dict[str, Brief | None] = {}
        self._final: set[str] = set()

    def index(self) -> None:
        """Finds the transcript files written since the last call."""
        roots = [("claude", claude.claude_home() / "projects", "*/*.jsonl"),
                 ("codex", codex.codex_home() / "sessions", "**/*.jsonl"),
                 ("codex", codex.codex_home() / "archived_sessions", "*.jsonl"),
                 ("omp", omp.omp_home() / "agent" / "sessions", "*/*.jsonl")]
        for harness, root, pattern in roots:
            for path in root.glob(pattern):
                # codex and omp prefix the session id with its start time.
                self._files[f"{harness}:{path.stem[-36:]}"] = path

    def transcript(self, address: str, live: bool = True) -> Transcript | None:
        """The session's transcript, up to date; None when this machine has none."""
        harness, _ = parse_address(address)
        if harness in ("claude", "codex", "omp"):
            path = self._files.get(address)
            if path is None:
                return None
            found = self._open.setdefault(address, JsonlTranscript(address, path))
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

    def brief(self, address: str) -> Brief | None:
        """How a session was started, from the head of its transcript only."""
        if address in self._open:
            return self._open[address].brief
        if address in self._briefs:
            return self._briefs[address]
        path = self._files.get(address)
        if path is None:
            found = self.transcript(address) if parse_address(address)[0] in ("cursor", "agy") else None
            return found.brief if found else None
        found, read = _head_brief(parse_address(address)[0], path)
        # A session too young for its first prompt is asked again; past that, how it started never changes.
        if found or read >= HEAD_BYTES or time.time() - path.stat().st_mtime > YOUNG_SECONDS:
            self._briefs[address] = found
        return found


def _head_brief(harness: str, path: Path) -> tuple[Brief | None, int]:
    """The brief near the top of a transcript file, and how many bytes were read to find it."""
    read = 0
    with path.open("rb") as handle:
        for line in handle:
            read += len(line)
            if any(marker in line for marker in BRIEF_MARKERS) and (event := _event(line)):
                for text in user_texts(harness, event):
                    if brief := brief_in(text):
                        return brief, read
            if read >= HEAD_BYTES:
                break
    return None, read


def notices(address: str) -> list[Message]:
    """The `--fyi` messages still kept for a session; they never enter its transcript."""
    try:
        lines = router.fyi_inbox(address).read_text().splitlines()
    except (OSError, router.LiveError):
        return []
    found = []
    for row in filter(None, map(_event, map(str.encode, lines))):
        for attributes, body in ENVELOPE.findall(row.get("text") or ""):
            facts = {key: html.unescape(value) for key, value in ATTRIBUTE.findall(attributes)}
            found.append(Message(facts.get("id") or row.get("id", ""), row.get("from", ""), address,
                                 float(row.get("at") or 0), ESCAPED_TAG.sub(r"<\1", body),
                                 facts.get("from-name", ""), facts.get("from-handle", ""), "fyi"))
    return found
