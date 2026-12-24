"""One swarm as a person follows it: who is in it, who started whom, its board and its direct messages.

A swarm belongs to no machine: its members may run anywhere on the relay, so every address is first
brought to the one form `World.local` gives it, whichever machine wrote it.

Nothing records a swarm as such, so it is put together from what its parts leave behind: the
spawn registry (agents still tracked by `live stop`), the board topic `swarm-<id>`, and the
members' transcripts, whose briefs and rosters name every member, stopped ones included.
"""

import re
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

from . import spawn, swarm
from .model import LiveSession, parse_address
from .swarm_history import History, Message, on_node
from .swarm_usage import added

USER = "user"
TEAM = ("lead", "member", "hire")
TOPIC = re.compile(r"swarm-([0-9a-f]{6})")
TMUX = re.compile(r"swarm-([0-9a-f]{6})-")
TITLE_LENGTH = 90
# A harness that never says whether it works is taken as busy while its transcript grew this recently.
ACTIVE_SECONDS = 60


@dataclass
class World:
    """What this machine and its relay know at one moment, shared by every swarm's view."""

    history: History
    registry: dict[str, spawn.Spawned] = field(default_factory=dict)
    live: dict[str, LiveSession] = field(default_factory=dict)
    # Relay sessions of other machines, by NODE/harness:id, as `router.remote_sessions` lists them.
    remote: dict[str, dict] = field(default_factory=dict)
    # Address -> @name, without the @.
    names: dict[str, str] = field(default_factory=dict)
    # Board topic -> its row, and its posts oldest first.
    topics: dict[str, dict] = field(default_factory=dict)
    posts: dict[str, list[dict]] = field(default_factory=dict)
    # Notes sent to `user`, as the inbox stores them.
    notes: list[dict] = field(default_factory=list)
    # This machine's name on the relay, which prefixes the addresses the board stores.
    node: str = ""

    def local(self, address: str) -> str:
        """The one form of an address: `harness:id` for this machine's sessions, `NODE/harness:id` for the others'."""
        prefix = f"{self.node}/"
        return self.history.address(address.removeprefix(prefix) if self.node else address)

    def tracked(self) -> dict[str, spawn.Spawned]:
        """The spawn registry by address."""
        return {self.local(row.address): row for row in self.registry.values() if row.address}

    def briefed(self) -> dict[str, str]:
        """Running session -> the swarm its brief names."""
        briefs = {address: self.history.brief(address) for address in [*self.live, *self.remote]}
        return {address: brief.swarm.swarm_id for address, brief in briefs.items() if brief and brief.swarm}


def swarm_ids(world: World) -> list[str]:
    """Every swarm with a board topic, a tracked member or a running one, in no particular order."""
    found = [match[1] for topic in world.topics if (match := TOPIC.fullmatch(topic))]
    found += [match[1] for name in world.registry if (match := TMUX.match(name))]
    # A member on another machine, or one a member hired, is recorded with its swarm but under another name.
    found += [row.swarm for row in world.registry.values() if row.swarm]
    found += world.briefed().values()
    return list(dict.fromkeys(found))


@dataclass
class _Team:
    """The addresses a swarm gathers, and how each one came in."""

    members: dict[str, str] = field(default_factory=dict)  # address -> the address that started it
    index: dict[str, int] = field(default_factory=dict)
    labels: dict[int, str] = field(default_factory=dict)
    initiator: str = ""
    lead: str = ""
    goal: str = ""
    cwd: str = ""
    subswarms: set[str] = field(default_factory=set)


def _gather(swarm_id: str, world: World) -> _Team:
    """Follows briefs, rosters and mentions out from the known members until nobody new turns up."""
    team = _Team()
    tracked = world.tracked()
    authors = {world.local(post.get("from", "")) for post in world.posts.get(swarm.topic(swarm_id), [])}
    seeds = {world.local(row.address) for row in swarm.members_of(swarm_id, world.registry) if row.address}
    running = {address for address, found in world.briefed().items() if found == swarm_id}
    seen: set[str] = set()
    pending = seeds | authors | running
    lead_index, rostered = 1, {}
    while pending:
        # Any fixed order will do: the same transcripts then always give the same swarm.
        address = min(pending)
        pending.remove(address)
        seen.add(address)
        brief = world.history.brief(address)
        if brief and brief.swarm and brief.swarm.swarm_id == swarm_id:
            facts = brief.swarm
            team.members[address] = team.initiator = world.local(facts.initiator)
            team.index[address] = facts.index
            team.goal, team.cwd = facts.goal, facts.cwd
            team.labels, lead_index = facts.labels, facts.lead
        elif brief and brief.swarm:
            if world.local(brief.by) in team.members:
                team.subswarms.add(brief.swarm.swarm_id)
            continue
        elif address in seeds or (brief and world.local(brief.by) in team.members):
            team.members[address] = world.local(brief.by if brief else tracked[address].by)
        elif brief and world.local(brief.by) == team.initiator and address in authors:
            team.members[address] = team.initiator
        else:
            continue
        transcript = world.history.transcript(address, address in world.live)
        if transcript is None:
            continue
        for message in transcript.messages.values():
            roster = swarm.read_roster(message.text)
            if roster and roster[0] == swarm_id:
                members = {number: world.local(on_node(member, transcript.node)) for number, member in roster[1].items()}
                rostered |= members
                team.index |= {member: number for number, member in members.items()}
                lead_index = roster[2]
        # A hire may be seen before the member that hired it: every mention is looked at again.
        mentions = {world.local(found) for found in transcript.mentions}
        pending |= {found for found in mentions | set(team.index) | authors
                    if found not in team.members and (found not in seen or _joins(found, team, world, authors))}
    # A Codex subagent's transcript opens with a copy of its parent's, brief included.
    for address in [a for a in team.members if a in team.index and rostered.get(team.index[a], a) != a]:
        del team.members[address]
    team.lead = next((address for address in team.members if team.index.get(address) == lead_index), "")
    team.initiator = team.initiator or next((by for by in team.members.values() if by), "")
    return team


def _joins(address: str, team: _Team, world: World, authors: set[str]) -> bool:
    """Whether an address passed over earlier now belongs, or leads to a sub-swarm, its starter having joined since."""
    brief = world.history.brief(address)
    if brief is None or (brief.swarm and brief.swarm.swarm_id in team.subswarms):
        return False
    by = world.local(brief.by)
    return by in team.members or (brief.swarm is None and by == team.initiator and address in authors)


def _mail(team: _Team, world: World) -> list[Message]:
    """Every message a member received, sent to the initiator or left for the person, oldest first."""
    found: dict[tuple[str, str], Message] = {}
    for address in [*team.members, team.initiator]:
        transcript = world.history.transcript(address, address in world.live) if address else None
        delivered = [*(transcript.messages.values() if transcript else ()), *world.history.notices(address)]
        for message in delivered:
            if address in team.members or world.local(message.sender) in team.members:
                found.setdefault((message.id, address), message)
    for note in world.notes:
        if world.local(note.get("from", "")) in team.members:
            found[(note["id"], USER)] = Message(note["id"], note["from"], USER, float(note.get("created") or 0),
                                                note.get("text") or "", note.get("name") or "")
    return sorted(found.values(), key=lambda message: message.at)


RUNNING = ("busy", "waiting", "idle", "paused")


def _status(address: str, last: float, world: World) -> str:
    """busy, waiting (on a question or an approval), idle, paused, ended, or unknown when its machine does not answer."""
    if session := world.live.get(address):
        if session.status in RUNNING:
            return session.status
        return "busy" if time.time() - last < ACTIVE_SECONDS else "idle"
    if row := world.remote.get(address):
        return row.get("status") if row.get("status") in RUNNING else "idle"
    node = address.rpartition("/")[0]
    # Only a machine that still publishes its sessions tells that this one is over.
    return "ended" if not node or any(other.startswith(f"{node}/") for other in world.remote) else "unknown"


def _short(address: str) -> str:
    harness, _, ident = address.partition(":")
    return f"{harness} {ident[:8]}" if ident else address


def _nickname(role: str, label: str, row: spawn.Spawned | None) -> str:
    """The few words that tell a person apart inside its swarm; empty when only its title can."""
    if role in ("initiator", "lead"):
        return role.capitalize()
    if role == "member":
        return label
    # A tmux session named by whoever hired the agent says its job; the default `<harness>-<folder>` does not.
    # An agent on another machine is recorded as `NODE:session`.
    session = row.tmux.rpartition(":")[2] if row else ""
    if session and not session.startswith(f"{row.harness}-"):
        return re.sub(r"^swarm-([0-9a-f]{6}-)?", "", session)
    return ""


def _first_line(text: str) -> str:
    line = next((line.strip(" #*") for line in text.splitlines() if line.strip(" #*")), "")
    return line if len(line) <= TITLE_LENGTH else line[:TITLE_LENGTH].rstrip() + "…"


def build(swarm_id: str, world: World) -> dict:
    """The swarm as JSON: people (initiator, members, outsiders), posts, messages, and its own facts."""
    team, topic = _gather(swarm_id, world), swarm.topic(swarm_id)
    posts = [{**post, "from": world.local(post.get("from", ""))} for post in world.posts.get(topic, [])]
    mail = _mail(team, world)
    messages = [{"id": message.id, "from": world.local(message.sender) or "unknown", "to": message.receiver,
                 "at": message.at, "text": message.text, "reply": message.reply} for message in mail]

    # The latest name each address went by; a stopped agent has no other source for it.
    titles = {world.local(message.sender): message.sender_title for message in mail if message.sender_title}
    titles |= {post["from"]: post["name"] for post in posts if post.get("name")}
    sent = Counter(message["from"] for message in messages)
    received = Counter(message["to"] for message in messages)
    posted = Counter(post["from"] for post in posts)
    tracked = world.tracked()

    def person(address: str, role: str, parent: str, by: str = "") -> dict:
        session, row = world.live.get(address), tracked.get(address)
        transcript = world.history.transcript(address, session is not None, fetch=role != "outside")
        brief = world.history.brief(address) if role != "initiator" else None
        harness = parse_address(address.rpartition("/")[2])[0] or ""
        name, label = world.names.get(address), team.labels.get(team.index.get(address, 0), "")
        remote = world.remote.get(address, {})
        return {"address": address, "role": role, "parent": parent, "by": by, "harness": harness,
                "node": "" if address == USER else address.rpartition("/")[0] or world.node,
                "name": "You" if address == USER else f"@{name}" if name else _nickname(role, label, row),
                "title": (session.title if session else "") or remote.get("title") or titles.get(address) or (row.tmux if row else "")
                or label or _short(address),
                "model": transcript.model if transcript else "", "index": team.index.get(address, 0),
                "status": "" if address == USER else _status(address, transcript.last_at if transcript else 0, world),
                "cwd": session.cwd if session else remote.get("cwd") or (row.cwd if row else "") or brief.swarm.cwd if brief and brief.swarm else "",
                "tmux": row.tmux if row and session else "", "brief": brief.text if brief else "",
                "started": (row.started if row else 0) or (transcript.first_at if transcript else 0),
                "last": transcript.last_at if transcript else 0, "readable": world.history.knows(address),
                "tokens": transcript.tokens if transcript and role != "outside" else {},
                "posts": posted[address], "sent": sent[address], "received": received[address]}

    people = [person(team.initiator, "initiator", "")] if team.initiator else []
    for address, by in team.members.items():
        role = "lead" if address == team.lead else "member" if address in team.index else "hire"
        # The members a swarm starts with answer to its lead, as does an agent the initiator adds later.
        parent = by if role == "hire" and by in team.members else team.lead
        people.append(person(address, role, team.initiator if role == "lead" else parent or team.initiator, by))
    # Two members on the same harness and model are told apart by their number.
    shared = Counter(row["name"] for row in people if row["name"])
    for row in people:
        if shared[row["name"]] > 1 and row["index"]:
            row["name"] += f" #{row['index']}"
    rank = {"initiator": 0, "lead": 1, "member": 2, "hire": 3}
    people.sort(key=lambda row: (rank[row["role"]], row["index"], row["started"]))
    inside = {row["address"] for row in people}
    others = {*(message[end] for message in messages for end in ("from", "to")), *posted} - inside
    people += [person(address, "outside", "") for address in sorted(others)]

    team_tokens = added(person["tokens"] for person in people if person["role"] in TEAM)
    row = world.topics.get(topic, {})
    times = [entry[key] for entries, key in ((posts, "created"), (messages, "at")) for entry in entries if entry[key]]
    started = min((p["started"] for p in people if p["role"] in ("lead", "member") and p["started"]), default=0)
    return {"id": swarm_id, "topic": topic, "title": row.get("title") or _first_line(team.goal) or f"Swarm {swarm_id}",
            "goal": team.goal, "cwd": team.cwd, "started": started or min(times, default=0),
            "last": max(times, default=started), "subswarms": sorted(team.subswarms), "people": people, "tokens": team_tokens,
            "posts": posts, "messages": messages}


def nest(views: dict[str, dict]) -> None:
    """Gives each view the swarms its members started, theirs included, with what each used."""
    def below(swarm_id: str, seen: set[str]) -> list[dict]:
        found = []
        for child in views[swarm_id]["subswarms"]:
            if child in views and child not in seen:
                seen.add(child)
                found += [{key: views[child][key] for key in ("id", "title", "tokens")}, *below(child, seen)]
        return found
    for swarm_id, view in views.items():
        view["nested"] = below(swarm_id, {swarm_id})


def summary(view: dict) -> dict:
    """The line a list of swarms needs from a view."""
    team = [person for person in view["people"] if person["role"] in TEAM]
    return {**{key: view[key] for key in ("id", "title", "started", "last")}, "members": len(team),
            "busy": sum(person["status"] == "busy" for person in team),
            "waiting": sum(person["status"] == "waiting" for person in team),
            "paused": sum(person["status"] == "paused" for person in team),
            "running": sum(person["status"] in RUNNING for person in team),
            "posts": len(view["posts"]), "messages": len(view["messages"])}


def newest_first(views: Iterable[dict]) -> list[dict]:
    return sorted(views, key=lambda view: view["last"] or time.time(), reverse=True)
