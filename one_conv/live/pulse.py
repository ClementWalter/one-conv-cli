"""What a swarm knows, how sure it is, and whether going on still pays: statistics over its board topic.

Agents that look at one question are like chains that sample one distribution. Their agreement is evidence
only as far as they are independent, and sampling should stop once more of it changes nothing. So:

- A claim is an estimate. Each voter gives the probability that it holds, before seeing the other votes.
- Votes are pooled as log-odds, weighted by how each voter checked. Voters on one coding tool share
  blind spots, so each further one adds less (the effective sample size of correlated chains).
- A claim is settled when the pooled estimate is far enough from even and nobody who ran something disagrees.
  It is split when voters contradict each other: more opinions do not cure that, an experiment does.
- What several people find without knowing of each other tells how much nobody has found yet
  (Chao's estimator, as for species seen once or twice).

The weights and thresholds are conventions, not measurements: they order the claims and tell when to stop, and
an error that every voter shares stays invisible to them.

A vote is a post tagged `vote` and with its claim; a claimed piece of work is one tagged `claim`. People who search
alone name the same thing differently: a post tagged `same` joins the names, and their votes. Everything
is read back from the posts, so every machine computes the same state.
"""

import math
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace

VOTE, CLAIM, SAME = "vote", "claim", "same"
# The tag of a post that reports something new.
FINDING = "finding"
# What a vote rests on, and what it weighs.
HOW = {"ran": 1.0, "read": 0.5, "guess": 0.15}
# Things found by two people before the estimate of what nobody found means anything: with fewer, the same thing may still
# go by two names.
OVERLAPS = 3
# How alike two voters on one coding tool are: 0 for independent, 1 for the same opinion twice.
LIKENESS = 0.5
SETTLED = 0.95
VOTERS = 2
# Voters contradict each other when one is above and another below these.
FOR, AGAINST = 0.65, 0.35
# No single vote is certain.
SUREST = 0.98
CLAIM_SECONDS = 3 * 3600
# A subject is hot when this many posts by this many people within HOT_SECONDS have not settled it.
HOT_POSTS, HOT_PEOPLE, HOT_SECONDS = 12, 4, 6 * 3600
# A tag on more than this share of the posts is what the topic is about, not one subject in it.
HOT_SHARE = 0.2
# A search that found at least DRY_FINDS things is dry when no other came up for this long, while this many posts were written.
DRY_FINDS, DRY_SECONDS, DRY_POSTS = 5, 5400, 20
# Posts about a claim after it was settled that make it worth a word.
LATE_POSTS = 5
DECISIONS = ("decision", "ruling")
# Tags that give a post its meaning here, so nothing voted on or claimed can bear their name.
RESERVED = {VOTE, CLAIM, SAME, FINDING, *DECISIONS}
# Tags that name a kind of post, not its subject.
KINDS = {*RESERVED, "charter", "verdict", "plan", "result", "resources", "state", "status", "review",
         "agree", "debate", "ledger", "ready", "taken", "handover", "landed", "proposal", "design", "validation", "milestone", "done",
         "signoff", "build", "docs", "progress", "draft", "roster", "staffing", "correction", "infra", "test", "tests"}
_VOTE = re.compile(r"vote (?P<item>\S+): (?P<p>[01](?:\.\d+)?) \((?P<how>ran|read|guess)(?P<found>, found it myself)?\)\n?(?P<why>.*)", re.DOTALL)
_SAME = re.compile(r"same (?P<kept>\S+): (?P<others>\S+(?: \S+)*)")
_CLAIM = re.compile(r"(?P<what>claim|release) (?P<item>\S+)(?:: (?P<note>.*))?", re.DOTALL)


def vote_text(item: str, p: float, how: str, found: bool, why: str) -> str:
    return f"vote {item}: {p:g} ({how}{', found it myself' if found else ''})\n{why.strip()}"


def same_text(kept: str, others: list[str]) -> str:
    return f"same {kept}: {' '.join(others)}"


def claim_text(item: str, note: str = "", release: bool = False) -> str:
    return f"{'release' if release else 'claim'} {item}" + (f": {note.strip()}" if note.strip() else "")


@dataclass(frozen=True)
class Vote:
    item: str
    by: str
    p: float
    how: str
    found: bool
    why: str
    seq: int
    at: float

    @property
    def family(self) -> str:
        """The coding tool of the voter's address, `NODE/harness:id`."""
        return self.by.rpartition("/")[2].partition(":")[0]


def read_vote(post: dict) -> Vote | None:
    found = _VOTE.fullmatch(post.get("text") or "") if VOTE in (post.get("tags") or []) else None
    if not found or not 0 <= float(found["p"]) <= 1:
        return None
    return Vote(found["item"], post["from"], float(found["p"]), found["how"], bool(found["found"]), found["why"], post["seq"],
                post.get("created") or 0.0)


@dataclass
class Item:
    """One claim and the votes on it: the last of each voter."""

    name: str
    votes: list[Vote] = field(default_factory=list)

    @property
    def weight(self) -> float:
        """How many independent voters who ran something these votes are worth."""
        return sum(self._families().values())

    def _families(self) -> dict[str, float]:
        weights = defaultdict(list)
        for vote in self.votes:
            weights[vote.family].append(HOW[vote.how])
        return {family: sum(each) / (1 + (len(each) - 1) * LIKENESS) for family, each in weights.items()}

    @property
    def p(self) -> float:
        """The pooled probability that the claim holds."""
        total = 0.0
        for family, weight in self._families().items():
            votes = [vote for vote in self.votes if vote.family == family]
            total += weight * sum(HOW[vote.how] * _logit(vote.p) for vote in votes) / sum(HOW[vote.how] for vote in votes)
        return 1 / (1 + math.exp(-total))

    @property
    def split(self) -> bool:
        """Whether voters contradict each other; a guess contradicts nobody."""
        checked = [vote.p for vote in self.votes if vote.how != "guess"]
        return bool(checked) and max(checked) >= FOR and min(checked) <= AGAINST

    @property
    def settled(self) -> bool:
        return len(self.votes) >= VOTERS and not self.split and max(self.p, 1 - self.p) >= SETTLED

    @property
    def status(self) -> str:
        return "split" if self.split else "settled" if self.settled else "open"


def _logit(p: float) -> float:
    p = min(max(p, 1 - SUREST), SUREST)
    return math.log(p / (1 - p))


def names(posts: list[dict]) -> dict[str, str]:
    """Claim -> the name it goes by, for those that somebody recognized as another one under a different name."""
    joined: dict[str, str] = {}
    for post in posts:
        found = _SAME.fullmatch(post.get("text") or "") if SAME in (post.get("tags") or []) else None
        if found:
            kept = joined.get(found["kept"], found["kept"])
            for other in found["others"].split():
                other = joined.get(other, other)
                if other != kept:
                    joined = {name: kept if now == other else now for name, now in joined.items()} | {other: kept}
    return joined


def items(posts: list[dict]) -> dict[str, Item]:
    joined = names(posts)
    last: dict[tuple[str, str], Vote] = {}
    found_first: set[tuple[str, str]] = set()
    for post in posts:
        if vote := read_vote(post):
            vote = replace(vote, item=joined.get(vote.item, vote.item))
            key = (vote.item, vote.by)
            if vote.found:
                found_first.add(key)
            # A changed mind does not undo having found it.
            last[key] = vote if vote.found or key not in found_first else replace(vote, found=True)
    result: dict[str, Item] = {}
    for vote in sorted(last.values(), key=lambda vote: vote.seq):
        result.setdefault(vote.item, Item(vote.item)).votes.append(vote)
    return result


@dataclass(frozen=True)
class Claim:
    item: str
    by: str
    note: str
    at: float


def claims(posts: list[dict], now: float | None = None) -> dict[str, Claim]:
    """Who has each piece of work: the first to claim it, until a release or CLAIM_SECONDS without a renewal."""
    held: dict[str, Claim] = {}
    for post in posts:
        found = _CLAIM.fullmatch(post.get("text") or "") if CLAIM in (post.get("tags") or []) else None
        if not found:
            continue
        item, at, holder = found["item"], post.get("created") or 0.0, held.get(found["item"])
        if holder and holder.by != post["from"] and at - holder.at < CLAIM_SECONDS:
            continue
        if found["what"] == "claim":
            held[item] = Claim(item, post["from"], found["note"] or (holder.note if holder else ""), at)
        else:
            held.pop(item, None)
    now = time.time() if now is None else now
    return {item: claim for item, claim in held.items() if now - claim.at < CLAIM_SECONDS}


def unseen(known: dict[str, Item]) -> tuple[float, int, int] | None:
    """(how many more are likely out there, found by one person only, found by two); None while nobody says it found anything."""
    times = [count for item in known.values() if (count := sum(vote.found for vote in item.votes))]
    if not times:
        return None
    once, twice = times.count(1), times.count(2)
    return once * (once - 1) / (2 * (twice + 1)), once, twice


@dataclass
class State:
    items: dict[str, Item]
    claims: dict[str, Claim]
    # Subject -> (posts, people) of what is much discussed without an outcome.
    hot: dict[str, tuple[int, int]]
    # Claims people still write about after they were settled -> how many posts since.
    late: dict[str, int]
    # Seconds since anything new came up, and posts since, once the search is dry.
    dry: tuple[float, int] | None
    unseen: tuple[float, int, int] | None
    decisions: list[dict]
    posts: int
    hours: float

    def of(self, status: str) -> list[Item]:
        return [item for item in self.items.values() if item.status == status]


def state(posts: list[dict], now: float | None = None) -> State:
    """The state a topic is in, from all its posts, oldest first."""
    now = time.time() if now is None else now
    known = items(posts)
    writers, count = defaultdict(set), defaultdict(int)
    for post in posts:
        if now - (post.get("created") or now) <= HOT_SECONDS:
            # A bare number names an issue or a pull request, the object of the work rather than a question in it.
            for tag in {tag for tag in post.get("tags") or [] if tag not in KINDS and not tag.isdigit()}:
                writers[tag].add(post["from"])
                count[tag] += 1
    settled = {name for name, item in known.items() if item.settled}
    recent = sum(now - (post.get("created") or now) <= HOT_SECONDS for post in posts)
    hot = {tag: (count[tag], len(writers[tag])) for tag in sorted(count, key=lambda tag: -count[tag])
           if count[tag] >= HOT_POSTS and len(writers[tag]) >= HOT_PEOPLE and count[tag] <= HOT_SHARE * max(recent, HOT_POSTS / HOT_SHARE)
           and tag not in settled}
    late = {}
    for name in settled:
        since = max(vote.seq for vote in known[name].votes)
        if (more := sum(post["seq"] > since and name in post["tags"] and post["tags"][0] != CLAIM for post in posts)) >= LATE_POSTS:
            late[name] = more
    dry, finds = None, [post for post in posts if FINDING in (post.get("tags") or []) or ((vote := read_vote(post)) and vote.found)]
    if len(finds) >= DRY_FINDS:
        newest = finds[-1]
        after, since = sum(post["seq"] > newest["seq"] for post in posts), now - (newest.get("created") or now)
        if since >= DRY_SECONDS and after >= DRY_POSTS:
            dry = (since, after)
    began = posts[0].get("created") or now if posts else now
    return State(known, claims(posts, now), hot, late, dry, unseen(known),
                 [post for post in posts if set(DECISIONS) & set(post.get("tags") or [])][-5:], len(posts), (now - began) / 3600)


# --- wording --------------------------------------------------------------------------------------

LISTED = 12


def headline(text: str, size: int = 160) -> str:
    words = " ".join(text.split())
    return words if len(words) <= size else words[:size - 1] + "…"


def _some(rows: list[str]) -> str:
    return "; ".join(rows[:LISTED]) + (f"; and {len(rows) - LISTED} more" if len(rows) > LISTED else "")


def verdict(item: Item) -> str:
    return f"{item.name} {'holds' if item.p >= 0.5 else 'does not hold'} ({max(item.p, 1 - item.p):.2f})"


def lines(found: State, topic: str, reader: str = "") -> list[str]:
    """The state in a few lines. A `reader` who has not voted on an open claim is not told how the others did."""
    def tally(item: Item) -> str:
        count = f"{len(item.votes)} vote{'s' if len(item.votes) != 1 else ''}"
        if reader and all(vote.by != reader for vote in item.votes):
            return f"{item.name} ({count}, hidden until yours)"
        return f"{item.name} {item.p:.2f} ({count}, worth {item.weight:.1f})"
    said = [f"# {topic}: {found.posts} posts in {found.hours:.1f} h"]
    if rows := found.of("settled"):
        said.append(f"settled, leave these: {_some([verdict(item) for item in rows])}")
    if rows := found.of("split"):
        said.append(f"split, run the experiment that tells the two sides apart: {_some([item.name for item in rows])}")
    if rows := found.of("open"):
        said.append(f"open, vote on what you can check: {_some([tally(item) for item in rows])}")
    if found.hot:
        said.append("much discussed, no outcome: " + _some([f"{tag} ({posts} posts by {people} people)"
                                                            for tag, (posts, people) in found.hot.items()]))
    if found.late:
        said.append("settled but still discussed: " + _some([f"{name} ({more} posts since)" for name, more in found.late.items()]))
    if found.claims:
        said.append("taken: " + _some([f"{claim.item} by {claim.by} since {time.strftime('%H:%M', time.localtime(claim.at))}"
                                       + (f" ({headline(claim.note, 60)})" if claim.note else "") for claim in found.claims.values()]))
    if found.unseen:
        more, once, twice = found.unseen
        said.append(f"search: {once} found by one person only, {twice} by two; " + (
            f"about {more:.0f} more are likely still unfound" if twice >= OVERLAPS else
            "too few found twice to tell what is left: join the names that mean the same, or let somebody else search"))
    if found.dry:
        said.append(f"dry: nothing new for {found.dry[0] / 3600:.1f} h, {found.dry[1]} posts since")
    for post in found.decisions:
        said.append(f"decision #{post['seq']}: {headline(post['text'])}")
    return said


def to_json(found: State, reader: str = "") -> dict:
    """The state as data, with the same votes hidden from `reader` as in `lines`."""
    def item(each: Item) -> dict:
        hidden = each.status == "open" and bool(reader) and all(vote.by != reader for vote in each.votes)
        return {"item": each.name, "status": each.status, "votes": len(each.votes),
                **({"hidden": True} if hidden else {"p": round(each.p, 3), "weight": round(each.weight, 2)})}
    return {"posts": found.posts, "hours": round(found.hours, 2), "items": [item(each) for each in found.items.values()],
            "claims": [claim.__dict__ for claim in found.claims.values()],
            "hot": [{"subject": tag, "posts": posts, "people": people} for tag, (posts, people) in found.hot.items()],
            "late": found.late, "dry": {"seconds": round(found.dry[0]), "posts": found.dry[1]} if found.dry else None,
            "unseen": {"estimate": round(found.unseen[0], 1), "found_once": found.unseen[1], "found_twice": found.unseen[2],
                       "reliable": found.unseen[2] >= OVERLAPS}
            if found.unseen else None,
            "decisions": [{"seq": post["seq"], "text": headline(post["text"])} for post in found.decisions]}


def alerts(found: State) -> dict[str, str]:
    """What the lead should act on: key -> one line. A key names one incident, so that it is told once."""
    told = {f"split {item.name}": f"- {item.name}: voters who checked contradict each other. No further opinion settles that: have "
            "somebody run the one test that tells the two sides apart." for item in found.of("split")}
    told |= {f"hot {tag}": f"- {tag}: {posts} posts by {people} people and no outcome. Give it one owner who decides or runs the "
             "test; everybody else goes back to other work." for tag, (posts, people) in found.hot.items()}
    told |= {f"late {name}": f"- {name} is settled, and {more} posts followed. Stop it." for name, more in found.late.items()}
    if found.dry:
        rest = (f" About {found.unseen[0]:.0f} more are likely out there."
                if found.unseen and found.unseen[2] >= OVERLAPS else "")
        told["dry"] = (f"- Nothing new came up for {found.dry[0] / 3600:.1f} hours, while {found.dry[1]} posts were written.{rest} "
                       "End the search and finish, or send fewer people to look in another way: other inputs, another tool, another model.")
    return told
