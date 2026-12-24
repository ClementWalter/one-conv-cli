"""The transcripts of every machine on the relay, read from its archive for `one-conv live swarm-view`.

Each bridge uploads its machine's sessions every minute, as the original files cut into
content-addressed chunks. An append only changes the last chunk, so following a transcript
costs its new chunks, and asking what changed costs one small request.

Downloads run on worker threads and are filed by `refresh`, on the thread that builds the views:
a page never waits for another machine's history, it fills in as the history arrives.
"""

import logging
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from types import SimpleNamespace

from .. import archive
from .swarm_history import HEAD_BYTES, Brief, JsonlTranscript, Transcript, TurnsTranscript, head_brief

logger = logging.getLogger(__name__)

# Archive source -> the harness its sessions are addressed with. Other sources hold no live sessions.
HARNESSES = {"claude": "claude", "codex": "codex", "omp": "omp", "cursor": "cursor", "cursor-cli": "cursor", "agy": "agy"}
JSONL = {"claude", "codex", "omp"}
WORKERS = 6
# How much of a session one download brings. A transcript full of images holds hundreds of megabytes.
PART_CHUNKS = 32
HEAD_CHUNKS = -(-HEAD_BYTES // archive.CHUNK_BYTES)
# The name of a session's `--fyi` inbox among its archived originals; no path, so nothing restores it as history.
INBOX = "fyi.jsonl"
UUID_LENGTH = 36


def session_address(source: str, session: str, locator: str) -> str:
    """`harness:id` of an archived session, or "" when its source holds no live sessions.

    A Codex subagent's file carries its parent's session id, so a file is known by the id in its own name.
    """
    harness = HARNESSES.get(source)
    if harness is None:
        return ""
    ident = locator.removesuffix(".jsonl")[-UUID_LENGTH:] if source in JSONL else session
    return f"{harness}:{ident}"


@dataclass(frozen=True)
class _Progress:
    """How far one file was read: the chunks it had then, and the bytes taken up to its last whole line."""

    chunks: list[str] = field(default_factory=list)
    offset: int = 0


@dataclass
class _Record:
    """One session's download so far."""

    transcript: Transcript | None = None
    # The `--fyi` messages it was left, as its inbox file holds them.
    inbox: str = ""
    revision: str = ""
    # By file name; the session's own file is "", as in `Transcript.usages`.
    files: dict[str, _Progress] = field(default_factory=dict)
    job: Future | None = None
    brief: Brief | None = None
    brief_revision: str = ""
    # How a session started no longer changes once its head is full.
    is_brief_final: bool = False
    brief_job: Future | None = None


@dataclass(frozen=True)
class _Download:
    # Empty when more of the session is left to read.
    revision: str
    # New whole lines of each file, and where they end; or every turn of a harness without JSONL files.
    lines: dict[str, bytes] = field(default_factory=dict)
    files: dict[str, _Progress] = field(default_factory=dict)
    turns: list | None = None
    inbox: str = ""
    is_restart: bool = False


def _files(row: dict, manifest: dict) -> dict[str, list[str]]:
    """The chunks of the session's own file, as "", and of each of its subagents, by file name."""
    found = {}
    for path, chunks in manifest["originals"].items():
        parts = path.replace("\\", "/").split("/")
        if parts[-1] == row["locator"]:
            found[""] = chunks
        elif "subagents" in parts and parts[-1].endswith(".jsonl"):
            found[parts[-1]] = chunks
    return found


class Archive:
    """Every archived session by address: `harness:id` when it is this machine's own, else `NODE/harness:id`."""

    def __init__(self, client: Callable[[], archive.ArchiveClient | None] = archive.configured_client):
        self._configured = client
        self._client: archive.ArchiveClient | None = None
        self._pool = ThreadPoolExecutor(WORKERS, thread_name_prefix="swarm-archive")
        self._since, self._generation = 0, None
        self._rows: dict[str, dict[str, dict]] = {}  # harness:id -> origin -> its newest row
        self._records: dict[str, _Record] = {}
        self.node = ""
        self.error = ""
        # Downloads filed since the start, which tells a slow reading from one that is stuck.
        self.filed = 0

    @property
    def pending(self) -> int:
        """How many downloads are under way."""
        return sum(job is not None for record in self._records.values() for job in (record.job, record.brief_job))

    @property
    def arriving(self) -> int:
        """How many sessions were never read to their end, as opposed to those that only grew."""
        return sum(not record.revision and (record.job is not None or record.brief_job is not None and not record.brief_revision)
                   for record in self._records.values())

    def list_changes(self) -> None:
        """Learns which sessions exist and which grew; keeps the last answer while the relay is silent."""
        try:
            self._client = self._configured()
            following = self._since
            while self._client and following is not None:
                page = self._client.request(f"conversations?since={following}")
                if self._generation not in (None, page["generation"]):  # Another store: its sequence starts over.
                    self._rows, self._since, self._generation, following = {}, 0, None, 0
                    continue
                self._generation = page["generation"]
                for row in page["items"]:
                    self._take(row)
                following = page["next"]
                self._since = page["sequence"] if following is None else following
            self.error = ""
        except (archive.ArchiveError, KeyError, TypeError) as error:
            self.error = str(error)

    def _take(self, row: dict) -> None:
        if not archive.valid_row(row) or not (address := session_address(row["source"], row["session"], row["locator"])):
            return
        origins = self._rows.setdefault(address, {})
        known = origins.get(row["origin"])
        if known is None or known["key"] == row["key"] or row["mtime"] >= known["mtime"]:
            origins[row["origin"]] = row

    def address(self, session: str) -> str:
        """Where `harness:id` runs, or "" when no machine archived it.

        A copy of a session keeps its id, so two machines may hold it: this one wins, then the first by name.
        """
        origins = self._rows.get(session)
        if not origins:
            return ""
        return session if self.node in origins else f"{min(origins)}/{session}"

    def _row(self, address: str) -> dict | None:
        node, _, session = address.rpartition("/")
        return self._rows.get(session, {}).get(node or self.node)

    def knows(self, address: str) -> bool:
        return self._row(address) is not None

    def transcript(self, address: str, fetch: bool = True) -> Transcript | None:
        """What has arrived of a session; `fetch` asks for what is missing."""
        row = self._row(address)
        if row is None:
            return None
        record = self._records.setdefault(address, _Record())
        if fetch and record.job is None and record.revision != row["revision"]:
            record.job = self._pool.submit(self._download, row, record.files)
        return record.transcript

    def inbox(self, address: str) -> str:
        """What has arrived of a session's `--fyi` inbox, with its transcript."""
        record = self._records.get(address)
        return record.inbox if record else ""

    def brief(self, address: str) -> Brief | None:
        """How a session was started, once the head of its transcript has arrived."""
        row = self._row(address)
        if row is None:
            return None
        record = self._records.setdefault(address, _Record())
        if record.transcript is not None:
            return record.transcript.brief
        if record.job is None and record.brief_job is None and not record.is_brief_final \
                and record.brief_revision != row["revision"]:
            record.brief_job = self._pool.submit(self._download_head, row)
        return record.brief

    def _download(self, row: dict, seen: dict[str, _Progress]) -> _Download:
        manifest = self._client.read_conversation(row["key"])
        inbox = self._client.read_chunks(manifest["originals"].get(INBOX, [])).decode("utf-8", "replace")
        if row["source"] not in JSONL:
            return replace(self._turns(row, manifest), inbox=inbox)
        files = _files(row, manifest)
        # Every chunk but the last one read is full, so an append leaves it as it was.
        is_restart = any(files.get(name, [])[:past.offset // archive.CHUNK_BYTES] != past.chunks[:past.offset // archive.CHUNK_BYTES]
                         or len(files.get(name, [])) < len(past.chunks) for name, past in seen.items())
        lines, progress, left = {}, {}, PART_CHUNKS
        for name, chunks in files.items():
            past = _Progress() if is_restart else seen.get(name, _Progress())
            progress[name] = past
            if chunks != past.chunks and left > 0:
                whole, inside = divmod(past.offset, archive.CHUNK_BYTES)
                data, end = b"", whole
                while end < len(chunks) and left > 0:
                    step = chunks[end:end + left]
                    data += self._client.read_chunks(step)
                    end, left = end + len(step), left - len(step)
                    if b"\n" not in data[inside:]:  # One line longer than a part is still read whole.
                        left = max(left, PART_CHUNKS)
                lines[name] = data[inside:data.rfind(b"\n") + 1]
                progress[name] = _Progress(chunks[:end], past.offset + len(lines[name]))
        is_whole = all(progress[name].chunks == chunks for name, chunks in files.items())
        return _Download(row["revision"] if is_whole else "", lines, progress, inbox=inbox, is_restart=is_restart)

    def _download_head(self, row: dict) -> _Download:
        manifest = self._client.read_conversation(row["key"])
        if row["source"] not in JSONL:
            return self._turns(row, manifest)
        chunks = _files(row, manifest).get("", [])[:HEAD_CHUNKS]
        return _Download(row["revision"], {"": self._client.read_chunks(chunks)}, {"": _Progress(chunks)})

    def _turns(self, row: dict, manifest: dict) -> _Download:
        return _Download(row["revision"], turns=[SimpleNamespace(**turn) for turn in self._client.read_field(manifest, "turns")])

    def refresh(self) -> None:
        """Files every download that has finished since the last call."""
        for address, record in self._records.items():
            if record.job is not None and record.job.done():
                job, record.job = record.job, None
                if found := self._result(address, job):
                    self._file(address, record, found)
            if record.brief_job is not None and record.brief_job.done():
                job, record.brief_job = record.brief_job, None
                if found := self._result(address, job):
                    self._file_head(address, record, found)

    def _result(self, address: str, job: Future) -> _Download | None:
        try:
            found = job.result()
            self.filed += 1
            return found
        except (archive.ArchiveError, KeyError, ValueError) as error:
            # Asked for again on the next build.
            logger.info("cannot read %s from the archive: %s", address, error)
            return None

    def _file(self, address: str, record: _Record, found: _Download) -> None:
        if found.turns is None:
            if record.transcript is None or found.is_restart:
                record.transcript = JsonlTranscript(address)
            for name, lines in found.lines.items():
                record.transcript.usage(name).feed(lines.splitlines()) if name else record.transcript.feed(lines)
        else:
            record.transcript = TurnsTranscript(address)
            record.transcript.refresh_from(found.turns)
        record.revision, record.files, record.inbox = found.revision or record.revision, found.files, found.inbox

    def _file_head(self, address: str, record: _Record, found: _Download) -> None:
        if found.turns is None:
            record.brief = head_brief(address, found.lines[""].splitlines(keepends=True))[0]
            is_full = len(found.files[""].chunks) >= HEAD_CHUNKS
        else:
            transcript = TurnsTranscript(address)
            transcript.refresh_from(found.turns)
            record.brief, is_full = transcript.brief, False
        record.brief_revision = found.revision
        record.is_brief_final = record.brief is not None or is_full
