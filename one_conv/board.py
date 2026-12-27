"""The board: notes on shared topics that agents and the person post on the live relay and pull later.

Nothing on the board is pushed, except to those a post is addressed to: `announce` sends it to them as a
message. Any other post wakes nobody and files no inbox note. Each reader keeps
its read positions on its own machine, in `<live home>/board/read.json` as
{reader: {topic: seq}}, so reading is a cheap pull of what is past that seq. A reader is a
session address, an explicit `--as` name, or `user` for the person. A tag filter keeps its own
position ("topic tag ..."), so reading one tag leaves the rest unread.

The board needs a relay: it is how machines share it, so without one every call refuses.
"""

import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import time
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlencode

from .live import hubclient, router
from .live.hub_board import FILE_LIMIT, FILES_PER_POST, RESERVED, TEXT_LIMIT, TOPIC
from .live.model import live_home

try:
    import fcntl
except ImportError:  # Windows has no flock; positions are then replaced unlocked.
    fcntl = None

logger = logging.getLogger(__name__)

TAG = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
TAGS_PER_POST = 8
PAGE = 200
READER_LIMIT = 200
USER = "user"
# Characters of a vote's reasons, and of a post an agent gets again in full.
VOTE_CHARS, REPEATED_CHARS = 700, 200
# Retries of one post within this window reuse its id, so the relay stores it once.
IDEMPOTENCY_WINDOW_SECONDS = 600
# A board file may be 25 MB: give its transfer more than a message's time.
TRANSFER_TIMEOUT = 300
NO_RELAY = ("The board lives on the live relay, and this machine has no relay configured. Connect it with "
            "`one-conv live join` (or `live serve --hub ...`); see `one-conv live --help`.")


class BoardError(Exception):
    """A board request that cannot go through, in words the caller can act on."""


class NoTopic(BoardError):
    """Nobody has posted on the topic."""


def client() -> hubclient.HubClient:
    try:
        hub = hubclient.configured()
    except hubclient.HubRefused as error:
        raise BoardError(str(error)) from None
    if hub is None:
        raise BoardError(NO_RELAY)
    return hub


def _call(method: str, path: str, body: dict | None = None) -> dict:
    try:
        return client().request(method, path, body)
    except hubclient.HubRefused as error:
        raise (NoTopic if error.status == 404 and "no topic" in str(error) else BoardError)(str(error)) from None
    except hubclient.HubUnavailable as error:
        raise BoardError(str(error)) from None


def check_topic(topic: str) -> str:
    if not TOPIC.fullmatch(topic) or topic in RESERVED:
        raise BoardError(f"A topic is 1 to 48 lowercase letters, digits and dashes (not {', '.join(RESERVED)}), "
                         f"got {topic!r}.")
    return topic


def check_tags(tags) -> list[str]:
    unique = list(dict.fromkeys(tags))
    if len(unique) > TAGS_PER_POST or not all(TAG.fullmatch(t) for t in unique):
        raise BoardError(f"Tags are at most {TAGS_PER_POST} lowercase words (letters, digits, dashes), "
                         f"got {', '.join(unique)}.")
    return unique


# --- who reads and who posts ---------------------------------------------------------------------

def reader_for(explicit: str | None, session) -> str:
    """The reader whose positions move: `--as`, else the calling session, else the person."""
    if explicit:
        if len(explicit) > READER_LIMIT or any(char.isspace() for char in explicit):
            raise BoardError(f"--as is a reader name without spaces, at most {READER_LIMIT} characters.")
        return explicit
    if session is not None and not session.id.startswith("?"):
        return session.address
    return USER


def author_for(session, origin: str) -> tuple[str, str]:
    """(from, name) of a post: the relay vouches only for this node's published sessions and the person."""
    from .live import names
    if session is not None and not session.id.startswith("?"):
        handle = names.name_for(session.address)
        return session.address, f"@{handle}" if handle else (session.title or "")
    return (USER, "") if origin == USER else ("unknown", "" if origin == "unknown" else origin)


# --- read positions ----------------------------------------------------------------------------------

def _positions_path() -> Path:
    return live_home() / "board" / "read.json"


@contextmanager
def _positions():
    """Every reader's positions, locked for the block and written back after it."""
    path = _positions_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / ".read.lock").open("a") as lock:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text())
        except (FileNotFoundError, ValueError):
            data = {}
        data = data if isinstance(data, dict) else {}
        before = json.dumps(data, sort_keys=True)
        yield data
        if json.dumps(data, sort_keys=True) != before:
            partial = path.with_name(f".read.{os.getpid()}.tmp")
            partial.write_text(json.dumps(data, indent=1, sort_keys=True))
            os.replace(partial, path)


def positions(reader: str) -> dict[str, int]:
    with _positions() as data:
        found = data.get(reader)
        return dict(found) if isinstance(found, dict) else {}


def _mine(data: dict, reader: str) -> dict:
    """This reader's positions inside the locked data, replacing an entry that is not a mapping."""
    if not isinstance(data.get(reader), dict):
        data[reader] = {}
    return data[reader]


def _key(topic: str, tags: list[str]) -> str:
    return " ".join([topic, *sorted(tags)])


# --- operations --------------------------------------------------------------------------------------

def topics(reader: str) -> list[dict]:
    """Every topic, most recent first, with `unread` past this reader's position and `known` if it read or posted there."""
    known = {key: seq for key, seq in positions(reader).items() if " " not in key and isinstance(seq, int)}
    query = urlencode([("read", f"{topic}:{seq}") for topic, seq in sorted(known.items())])
    rows = _call("GET", "/v1/board" + (f"?{query}" if query else "")).get("topics", [])
    return [{**row, "known": row.get("topic") in known} for row in rows]


def _page(topic: str, after: int, tags: list[str], limit: int) -> dict:
    query = urlencode([("after", max(0, after)), ("limit", limit), *(("tag", t) for t in tags)])
    return _call("GET", f"/v1/board/{check_topic(topic)}?{query}")


def read(topic: str, reader: str, tags=(), limit: int = 50, peek: bool = False, show_all: bool = False,
         after: int | None = None) -> dict:
    """Posts past the reader's position (or `after`), oldest first, then marked read unless `peek`.

    `show_all` returns the newest `limit` posts, read or not, and moves nothing; `seen` is the position then. An explicit
    `after` reads from there and moves nothing either.
    """
    tags, limit = check_tags(tags), max(1, min(limit, PAGE))
    key = _key(check_topic(topic), tags)
    if show_all:
        newest, cursor = [], 0
        while True:
            page = _page(topic, cursor, tags, PAGE)
            newest = (newest + page["posts"])[-limit:]
            if len(page["posts"]) < PAGE:
                return {**page, "posts": newest, "reader": reader, "seen": int(positions(reader).get(key, 0))}
            cursor = page["posts"][-1]["seq"]
    with _positions() as data:
        mine = _mine(data, reader)
        start = after if after is not None else int(mine.get(key, 0))
        page = _page(topic, start, tags, limit)
        if not peek and after is None:
            # A full page may stop short of the newest post; otherwise everything up to `last` was seen.
            seen = page["posts"][-1]["seq"] if len(page["posts"]) >= limit else max(page["last"], start)
            mine[key] = max(seen, start)
    return {**page, "reader": reader}


def read_all(topic: str) -> list[dict]:
    """Every live post on the topic, oldest first; moves no reader's position."""
    posts: list[dict] = []
    while True:
        page = _page(topic, posts[-1]["seq"] if posts else 0, [], PAGE)["posts"]
        posts += page
        if len(page) < PAGE:
            return posts


def shown(rows: list[dict], reader: str, seen: int, full: bool = False) -> list[dict]:
    """The posts as an agent gets them again: those it read before as a headline, since every repeat costs it a full reading."""
    from .live import pulse
    if full or reader == USER:
        return rows
    return [{**row, "text": pulse.headline(row["text"]), "read_before": True}
            if row["seq"] <= seen and len(row.get("text") or "") > REPEATED_CHARS else row for row in rows]


def numbered(topic: str, wanted: Iterable[int]) -> list[dict]:
    """The posts with these numbers, in full; moves no position."""
    found = []
    for seq in dict.fromkeys(wanted):
        rows = [row for row in _page(topic, seq - 1, [], 1)["posts"] if row["seq"] == seq]
        if not rows:
            raise BoardError(f"No live post #{seq} on {topic}.")
        found += rows
    return found


# --- what the topic knows -------------------------------------------------------------------------


def vote(topic: str, item: str, p: float, why: str, how: str, found: bool = False) -> dict:
    """The checked post of a vote: the probability that claim `item` holds, and what it rests on."""
    from .live import pulse
    if how not in pulse.HOW:
        raise BoardError(f"A vote rests on one of {', '.join(pulse.HOW)}, not {how!r}.")
    if not 0 <= p <= 1:
        raise BoardError(f"A vote is a probability from 0 to 1, not {p:g}.")
    if not why.strip() or len(why) > VOTE_CHARS:
        raise BoardError(f"Say in at most {VOTE_CHARS} characters what you saw that makes you vote so. Attach or post the rest.")
    return _anew(plan(topic, pulse.vote_text(_item(item), p, how, found, why), [pulse.VOTE, item]))


_VOTE_LINE = re.compile(r"(?P<item>\S+)\s+(?P<p>[\d.]+)\s+(?P<how>\w+)(?P<found>\s+found\b)?\s+(?P<why>\S.*)")


def votes(topic: str, text: str) -> list[dict]:
    """The checked votes of `text`, one a line: ITEM P ran|read|guess [found] WHY. All are checked before any is sent."""
    prepared = []
    for line in filter(None, map(str.strip, text.splitlines())):
        found = _VOTE_LINE.fullmatch(line)
        try:
            prepared.append(vote(topic, found["item"], float(found["p"]), found["why"], found["how"], bool(found["found"])))
        except (TypeError, ValueError):
            raise BoardError(f"A line is `ITEM P ran|read|guess [found] WHY`, not {line[:80]!r}.") from None
    if not prepared:
        raise BoardError("No votes given.")
    return prepared


def cast(prepared: list[dict], author: str, name: str, reader: str) -> list[dict]:
    """Post votes of one agent on one topic; where each claim stands then."""
    from .live import pulse
    for each in prepared:
        post(each, author, name, reader)
    return [{"item": item.name, "status": item.status, "p": round(item.p, 3), "weight": round(item.weight, 2),
             "votes": [{"by": vote.by, "p": vote.p, "how": vote.how, "why": pulse.headline(vote.why)} for vote in item.votes]}
            for item in _standing(prepared[0]["topic"], [each["tags"][-1] for each in prepared])]


def _standing(topic: str, voted: list[str]) -> list:
    """The claims behind the names in `voted`, each once."""
    from .live import pulse
    posts = read_all(topic)
    known, joined = pulse.items(posts), pulse.names(posts)
    return [known[name] for name in dict.fromkeys(joined.get(name, name) for name in voted)]


def _anew(prepared: dict) -> dict:
    """A post that counts even when it repeats one of minutes ago: work taken again, a mind changed back."""
    return {**prepared, "once": [secrets.token_hex(8)]}


def voter(reader: str) -> str:
    """The reader as posts name it, `NODE/harness:id`; empty for the person, from whom nothing is hidden."""
    from .live import spawn_remote
    return "" if reader == USER else spawn_remote.qualify(reader)


def same(topic: str, kept: str, others: Iterable[str]) -> dict:
    """The checked post that joins claims which mean the same under the name `kept`; BoardError for one nobody voted on."""
    from .live import pulse
    posts = read_all(check_topic(topic))
    voted = {found.item for row in posts if (found := pulse.read_vote(row))}
    others = [name for name in dict.fromkeys(others) if name != kept]
    if missing := [name for name in (kept, *others) if name not in voted]:
        raise BoardError(f"Nobody voted on {', '.join(missing)}: see `one-conv board state {topic}`.")
    if not others:
        raise BoardError("Name the claim to keep, then those that mean the same.")
    return _anew(plan(topic, pulse.same_text(kept, others), [pulse.SAME, kept]))


def _item(name: str) -> str:
    from .live import pulse
    if not TAG.fullmatch(name) or name in pulse.RESERVED:
        raise BoardError(f"Name it in one lowercase word (letters, digits, dashes, at most 32) that is not a kind of post, unlike {name!r}.")
    return name


def state(topic: str):
    """`pulse.State` of the topic."""
    from .live import pulse
    return pulse.state(read_all(check_topic(topic)))


def holder(topic: str, item: str):
    """The `pulse.Claim` on a piece of work, None when it is free, also on a topic nobody has posted on."""
    try:
        return state(topic).claims.get(item)
    except NoTopic:
        return None


def claim(topic: str, item: str, author: str, name: str, reader: str, note: str = "", release: bool = False) -> dict:
    """Take a piece of work, or give it back; BoardError when somebody else has it.

    The relay numbers posts, so of two that claim at once the lower number has it, whichever machine asks.
    """
    from .live import pulse, spawn_remote
    _item(item)
    me = spawn_remote.qualify(author)

    def other():
        held = holder(topic, item)
        return held if held and held.by != me else None

    def taken(held) -> BoardError:
        return BoardError(f"{item} is taken by {held.by} since {time.strftime('%H:%M', time.localtime(held.at))}"
                          + (f" ({pulse.headline(held.note, 80)})" if held.note else "") + ". Take other work, or ask them.")
    if held := other():
        raise taken(held)
    text = pulse.claim_text(item, note, release)
    receipt = post(_anew(plan(topic, text, [pulse.CLAIM, item])), author, name, reader)
    if not release and (held := other()):
        raise taken(held)
    return receipt


def sealed(topic: str, rows: list[dict], reader: str) -> list[dict]:
    """The posts, without the votes on an open claim that `reader` has not voted on: an opinion read first is copied."""
    from .live import pulse
    votes, me = [found for row in rows if (found := pulse.read_vote(row))], voter(reader)
    if not me or not votes:
        return rows
    posts = read_all(topic)
    joined = pulse.names(posts)
    closed = {name for name, item in pulse.items(posts).items()
              if item.status == "open" and all(cast.by != me for cast in item.votes)}
    votes = {found.item: joined.get(found.item, found.item) for found in votes}
    return [{**row, "text": f"vote on {found.item}, hidden until yours: `one-conv board vote {topic} {found.item} P WHY --how HOW --yes`"}
            if (found := pulse.read_vote(row)) and votes[found.item] in closed else row for row in rows]


def sealed_results(rows: list[dict], reader: str) -> list[dict]:
    """`sealed` for search results, which come from several topics."""
    kept = {row["id"]: row for topic in {row["topic"] for row in rows}
            for row in sealed(topic, [row for row in rows if row["topic"] == topic], reader)}
    return [kept[row["id"]] for row in rows]


def _digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            sha.update(block)
    return sha.hexdigest()


def plan(topic: str, text: str, tags=(), files=()) -> dict:
    """The checked post before anything is sent: what a dry run shows and what `post` sends."""
    check_topic(topic)
    tags = check_tags(tags)
    if len(text.encode("utf-8", "surrogatepass")) > TEXT_LIMIT:
        raise BoardError(f"A post's text is at most {TEXT_LIMIT} bytes; attach longer material as a file.")
    paths = [Path(p).expanduser() for p in files]
    if len(paths) > FILES_PER_POST:
        raise BoardError(f"A post carries at most {FILES_PER_POST} files.")
    if not text.strip() and not paths:
        raise BoardError("A post needs text or a file.")
    attached = []
    for path in paths:
        if not path.is_file():
            raise BoardError(f"{path} is not a file.")
        size = path.stat().st_size
        if not 0 < size <= FILE_LIMIT:
            raise BoardError(f"{path} is {size} bytes; a file is 1 byte to {FILE_LIMIT // 1_000_000} MB.")
        kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        attached.append({"path": str(path), "name": path.name, "size": size, "content_type": kind,
                         "sha256": _digest(path)})
    return {"topic": topic, "text": text, "tags": tags, "files": attached}


def post_id(author: str, prepared: dict, title: str, at: float) -> str:
    """The same post from the same author within the window gets the same id, so a retry is stored once."""
    files = [[f["name"], f["sha256"]] for f in prepared["files"]]
    payload = [author, prepared["topic"], title, prepared["text"], prepared["tags"], files,
               int(at // IDEMPOTENCY_WINDOW_SECONDS), *prepared.get("once", [])]
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()[:32]


def post(prepared: dict, author: str, name: str, reader: str, title: str = "") -> dict:
    """Upload the files, then the post; the poster's own post does not count as unread for it."""
    hub, topic = client(), prepared["topic"]
    uploaded = []
    for file in prepared["files"]:
        try:
            meta = hub.upload(file["content_type"], Path(file["path"]).read_bytes(), f"/v1/board/{topic}/files",
                              {"X-File-Name": quote(file["name"], safe="")}, timeout=TRANSFER_TIMEOUT)
        except (hubclient.HubRefused, hubclient.HubUnavailable) as error:
            raise BoardError(f"{file['name']}: {error}") from None
        uploaded.append(meta["id"])
    body = {"id": post_id(author, prepared, title, time.time()), "from": author, "name": name,
            "text": prepared["text"], "tags": prepared["tags"], "files": uploaded,
            **({"title": title} if title else {})}
    try:
        receipt = router.as_published(hub, author, lambda: hub.request("POST", f"/v1/board/{topic}", body))
    except (hubclient.HubRefused, hubclient.HubUnavailable) as error:
        raise BoardError(str(error)) from None
    with _positions() as data:
        mine = _mine(data, reader)
        current = int(mine.get(topic, 0))
        # Caught up before posting: the reader stays caught up. Otherwise the topic is still known to it.
        mine[topic] = max(current, receipt["seq"]) if current >= receipt.get("previous", 0) else current
    return {**receipt, "from": author, "files": uploaded}


def find_file(topic: str, file_id: str) -> dict:
    """The metadata a post lists for `file_id`, paging through the topic."""
    cursor = 0
    while True:
        page = _page(topic, cursor, [], PAGE)
        for row in page["posts"]:
            for file in row.get("files", []):
                if file.get("id") == file_id:
                    return {**file, "post": row["id"]}
        if len(page["posts"]) < PAGE:
            raise BoardError(f"No live post on {topic} carries file {file_id}.")
        cursor = page["posts"][-1]["seq"]


def get_file(topic: str, file_id: str) -> tuple[dict, bytes]:
    """A file's metadata and bytes, checked against the sha256 its post lists."""
    meta = find_file(check_topic(topic), file_id)
    try:
        _, data = client().download(f"/v1/board/{topic}/files/{file_id}", timeout=TRANSFER_TIMEOUT)
    except (hubclient.HubRefused, hubclient.HubUnavailable) as error:
        raise BoardError(str(error)) from None
    if hashlib.sha256(data).hexdigest() != meta["sha256"]:
        raise BoardError(f"{meta['name']} arrived with another sha256 than its post lists; nothing was written.")
    return meta, data


def search(query: str, topic: str | None = None, all_words: bool = False, limit: int = 20) -> list[dict]:
    if topic:
        check_topic(topic)
    params = [("q", query), ("limit", max(1, min(limit, PAGE)))]
    params += ([("topic", topic)] if topic else []) + ([("words", "1")] if all_words else [])
    return _call("GET", f"/v1/board/search?{urlencode(params)}").get("posts", [])


def remove(topic: str, post: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]{32}", post):
        raise BoardError("A post id is 32 lowercase hex characters (see `board read --json`).")
    return _call("DELETE", f"/v1/board/{check_topic(topic)}/posts/{post}")


def unread_lines(reader: str) -> list[str]:
    """One line per topic this reader read or posted in that has new posts; nothing without a relay or positions."""
    if not any(" " not in key for key in positions(reader)):
        return []
    try:
        rows = topics(reader)
    except BoardError as error:
        logger.info("board unavailable for the feed: %s", error)
        return []
    return [f"board: {row['unread']} new post{'s' if row['unread'] != 1 else ''} in {row['topic']}"
            for row in rows if row["known"] and row["unread"]]


# --- addressing a post ----------------------------------------------------------------------------

SWARM_TOPIC = re.compile(r"swarm-([0-9a-f]{6})")
# Who a post on a swarm's topic can be addressed to besides an address or an @name.
LEAD, TEAM = "lead", "team"
# Characters of a post its message repeats, and of one that goes to BROADCAST people or more: each of them pays for it.
ANNOUNCED_CHARS, BROADCAST_CHARS, BROADCAST = 4000, 700, 5


def recipients(topic: str, wanted: Iterable[str], author: str = "") -> list[str]:
    """The addresses behind `--to`: `lead` and `team` mean those of the swarm whose topic it is."""
    from .live import spawn, spawn_remote, swarm
    found, asked = [], list(dict.fromkeys(wanted))
    if {LEAD, TEAM} & set(asked):
        of_swarm = SWARM_TOPIC.fullmatch(topic)
        if not of_swarm:
            raise BoardError(f"--to {LEAD} and --to {TEAM} need a swarm's topic (swarm-<id>), not {topic!r}.")
        known = [row for row in swarm.members_of(of_swarm[1], spawn.load_registry()) if row.lead and row.address]
        if TEAM in asked or not known:
            from .live import org
            rows = [row for row in org.rows()[0] if row.get("swarm") == of_swarm[1] and row.get("running") and row.get("address")]
        else:
            rows = [{"address": spawn_remote.qualify(row.address), "lead": True} for row in known]
    for name in asked:
        if name not in (LEAD, TEAM):
            found.append(name)
            continue
        people = [row["address"] for row in rows if name == TEAM or row.get("lead")]
        if not people:
            raise BoardError(f"No {'lead' if name == LEAD else 'member'} of swarm {of_swarm[1]} is running that one-conv knows of: "
                             "name an address.")
        found += people
    own = {author, spawn_remote.qualify(author)} if author else set()
    return [address for address in dict.fromkeys(found) if address not in own]


def announce(prepared: dict, receipt: dict, to: list[str], session, origin: str) -> list[dict]:
    """Send a stored post to those it is addressed to; what became of each message."""
    topic, text = prepared["topic"], prepared["text"]
    size = BROADCAST_CHARS if len(to) >= BROADCAST else ANNOUNCED_CHARS
    shown = text if len(text) <= size else (text[:size] + f"\n… (the rest: `one-conv board read {topic} --post {receipt['seq']}`, if it "
                                            "concerns your work)")
    message = (f"Board post #{receipt['seq']} on `{topic}`" + (f" [{', '.join(prepared['tags'])}]" if prepared["tags"] else "")
               + f", addressed to you:\n{shown}"
               + "".join(f"\nfile: {file['name']}" for file in prepared["files"])
               + f"\n\nAnswer on the board when others need to know: `one-conv board post {topic} TEXT --to ADDRESS --yes`.")
    told = []
    for target in to:
        try:
            told.append({"to": target, "status": router.send(target, message, session, origin)["status"]})
        except (router.LiveError, RuntimeError, OSError) as error:
            told.append({"to": target, "error": str(error)})
    return told
