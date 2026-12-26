"""The organization of a running swarm: who does what, on which model, and where each one stands.

Every machine of the relay is asked what it runs, so the chart is the same wherever it is drawn. It
shows agents that one-conv still tracks: one that was stopped is gone from it, and stays in `live swarm-view`.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import charter, hubclient, nodes, remote, spawn_remote, subs
from .swarm_usage import KINDS, added

# Agents of which a machine sends the tokens it counts from their transcripts, some of which are large.
SECONDS = 90.0


@dataclass
class Chart:
    """A swarm, its people and the departments and teams under it."""

    id: str
    goal: str = ""
    department: str = ""
    people: list[dict] = field(default_factory=list)
    teams: list["Chart"] = field(default_factory=list)
    # Machines that did not answer: their agents are missing here, not gone.
    silent: list[str] = field(default_factory=list)

    def everybody(self) -> list[dict]:
        return [*self.people, *(person for team in self.teams for person in team.everybody())]

    def to_json(self) -> dict:
        return {"id": self.id, "goal": self.goal, "department": self.department, "people": self.people,
                "teams": [team.to_json() for team in self.teams], "silent": self.silent}


def _others() -> list[str]:
    try:
        hub = hubclient.configured()
        return [row["node"] for row in nodes.listed(hub) if row.get("online") and row["node"] != hub.node] if hub else []
    except (hubclient.HubUnavailable, hubclient.HubRefused):
        return []


def rows(tokens: bool = False) -> tuple[list[dict], list[str]]:
    """Every agent one-conv tracks on any machine, and the machines that did not answer."""
    def ask(node: str) -> list[dict] | None:
        try:
            return remote.call(node, "agents", timeout=SECONDS, tokens=tokens, org=True).get("rows") or []
        except (remote.Unreachable, remote.Refused):
            return None
    others = _others()
    with ThreadPoolExecutor(max_workers=max(1, len(others))) as pool:
        answers = dict(zip(others, pool.map(ask, others)))
    own = spawn_remote.own_node()
    found = [*spawn_remote.described(tokens), *(row for answer in answers.values() for row in answer or [])]
    # The machine that started an agent elsewhere knows its role; the one it runs on knows the rest.
    pointers = {(row["node"], row["tmux"].partition(":")[2]): row for row in found if ":" in row["tmux"]}
    agents = {}
    for row in found:
        if ":" in row["tmux"]:
            continue
        pointer = pointers.get((row["node"], row["tmux"]), {})
        agents[row["node"], row["tmux"]] = {**row, "role": row.get("role") or pointer.get("role") or "",
                                            "lead": bool(row.get("lead") or pointer.get("lead"))}
    return list(agents.values()), [node for node, answer in answers.items() if answer is None and node != own]


def status(row: dict) -> str:
    """What an agent does, in a few words."""
    if not row.get("running"):
        return "ended"
    if row.get("paused"):
        return "paused"
    if row.get("relieved_by"):
        return f"out of credit, relieved by {row['relieved_by']}"
    if row.get("spent") is not None:
        return f"out of credit{subs.until_words(row['spent'])}"
    if row.get("trouble"):
        return "cannot take a turn"
    if row.get("prompt"):
        return "waits on a prompt"
    return "busy" if row.get("busy") else "idle"


def chart(swarm_id: str, tokens: bool = False) -> Chart | None:
    """The swarm, with what its members started below it; None when no machine tracks a member."""
    agents, silent = rows(tokens)
    seen: set[str] = set()

    def draw(name: str) -> Chart:
        seen.add(name)
        known = charter.load(name)
        people = sorted((row for row in agents if row.get("swarm") == name), key=lambda row: (not row["lead"], row.get("started") or 0))
        result = Chart(name, known.goal if known else "", known.department if known else "",
                       [{**row, "status": status(row)} for row in people])
        inside = {row["address"] for row in people if row.get("address")}
        below = dict.fromkeys(row["swarm"] for row in agents if row.get("swarm") and row.get("by") in inside)
        result.teams = [draw(child) for child in below if child not in seen]
        return result
    found = draw(swarm_id)
    found.silent = silent
    return found if found.everybody() else None


def running() -> list[str]:
    """The swarms with a tracked member anywhere that no other swarm started, newest first."""
    agents, _ = rows()
    started = {row["swarm"]: row.get("started") or 0 for row in agents if row.get("swarm") and row.get("running")}
    inside = {row["address"]: row["swarm"] for row in agents if row.get("swarm") and row.get("address")}
    below = {row["swarm"] for row in agents if row.get("swarm") and inside.get(row.get("by"), row["swarm"]) != row["swarm"]}
    return sorted(started.keys() - below, key=lambda name: -started[name])


# --- wording --------------------------------------------------------------------------------------


def _count(number: int) -> str:
    return f"{number / 1e6:.1f}M" if number >= 1e6 else f"{number / 1e3:.0f}k" if number >= 1000 else str(number)


def tokens_words(tokens: dict) -> str:
    """`opus 1.2M in, 40k out, 30M cached`, by model."""
    return "; ".join(f"{model} " + ", ".join(f"{_count(spent.get(kind, 0))} {KIND_WORDS[kind]}" for kind in KINDS if spent.get(kind))
                     for model, spent in tokens.items())


KIND_WORDS = {"input": "in", "output": "out", "cached": "cached"}


def lines(found: Chart, tokens: bool = False, depth: int = 0) -> list[str]:
    """The chart as indented text, each team under the swarm its founder works in."""
    pad = "  " * depth
    name = f"{found.department} department, " if found.department else ""
    goal = " ".join(found.goal.split())
    said = [f"{pad}{name}swarm {found.id}" + (f": {goal[:90]}{'…' if len(goal) > 90 else ''}" if goal else "")]
    for person in found.people:
        # A tmux session named by whoever hired the agent says its job.
        role = " ".join(filter(None, ["lead" if person["lead"] else "", person["role"]])) or person["tmux"]
        kind = f"{person['harness']} {person.get('model') or ''}".strip()
        said.append(f"{pad}  {role:<30.44}  {kind:<22}  {person['status']:<12}  {person.get('address') or person['tmux']}")
        if tokens and (words := tokens_words(person.get("tokens") or {})):
            said.append(f"{pad}  {'':<30}  {words}")
    for team in found.teams:
        said += lines(team, tokens, depth + 1)
    if not depth:
        if tokens:
            said.append(f"total: {tokens_words(added(person.get('tokens') or {} for person in found.everybody())) or 'nothing recorded'}")
        said += [f"{node} did not answer: its agents are missing here" for node in found.silent]
    return said
