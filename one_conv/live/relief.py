"""Another agent takes over from one whose subscription ran out of credit.

The successor runs on another subscription, in the same folder, where the work lies as its
predecessor left it. It is told to read the predecessor's conversation and to carry on, and messages to
the predecessor reach it from then on. All of it happens on the machine both run on, without any
agent: when a subscription runs out, the lead that would have seen to it is often stopped as well.

The predecessor keeps its session. Once its credit is back it is told who has its work, and gets its
own messages again: the lead has one more member to give work to.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

from .. import rollout
from . import remote, spawn, spawn_remote, spent, subs, swarm

# Characters of the predecessor's own brief that the successor's repeats.
BRIEF_CHARS = 20_000
# Turns of the predecessor's conversation a successor is told to start with.
TURNS = 40


class NoRelief(RuntimeError):
    """Nobody on this machine can take over: no other subscription has credit left."""


@dataclass(frozen=True)
class Facts:
    """What the swarm's watcher knows and the machine does not."""

    swarm_id: str
    lead: bool = False
    initiator: str = ""


def ranked(old: spawn.Spawned, backups: list[swarm.Member], known: list[subs.Sub], model_only: bool = False) -> list[swarm.Member]:
    """Who may take over from `old`, best first: in the order of `backups`, those about to run out last."""
    by_harness, found = {sub.harness: sub for sub in known}, []
    gone = by_harness.get(old.harness)
    for member in backups:
        sub = by_harness.get(member.harness)
        if sub is None or member in found or member == swarm.Member(old.harness, old.model):
            continue
        if member.harness == old.harness and not model_only:
            continue
        # Another harness logged in to the same account has the same nothing left.
        if not model_only and gone and gone.account and sub.account == gone.account:
            continue
        if sub.for_model(member.model).state in subs.USABLE:
            found.append(member)
    return sorted(found, key=lambda member: by_harness[member.harness].for_model(member.model).state == subs.LOW)


def staffed(members: list[swarm.Member], known: dict[str, list[subs.Sub]], backups: list[swarm.Member] | None,
            chosen: bool) -> tuple[list[swarm.Member], list[str]]:
    """The members a swarm can start with, and what was changed: one that could not take a turn is replaced.

    `known` holds the subscriptions of each machine that was asked. When nobody `chose` the members, one
    that cannot work is left out: the others are there already.
    """
    result, notes = [], []
    for member in members:
        there = known.get(member.node, [])
        sub = next((sub.for_model(member.model) for sub in there if sub.harness == member.harness), None)
        if sub is None or sub.state in subs.USABLE:
            result.append(member)
            continue
        wanted = [replace(other, node="") for other in members] if backups is None else backups
        wanted = list(dict.fromkeys([*wanted, *(swarm.Member(name) for name in spawn.SPAWNABLE)] if backups is None else wanted))
        old = spawn.Spawned("", member.harness, "", model=member.model)
        spare = ranked(old, wanted, there, model_only=sub.state != next(s.state for s in there if s.harness == member.harness))
        if not chosen:
            notes.append(f"{member.label} is left out ({subs.describe(sub)})")
        elif spare:
            result.append(replace(spare[0], node=member.node))
            notes.append(f"{result[-1].label} starts instead of {member.label} ({subs.describe(sub)})")
        else:
            result.append(member)
            notes.append(f"{member.label} will not be able to work ({subs.describe(sub)}), and nothing else can replace it there")
    return result, notes


def default_backups(rows: list[spawn.Spawned]) -> list[swarm.Member]:
    """The swarm's own lineup first, then every harness on its default model."""
    lineup = [swarm.Member(row.harness, row.model) for row in sorted(rows, key=lambda row: row.started)]
    return list(dict.fromkeys([*lineup, *(swarm.Member(harness) for harness in spawn.SPAWNABLE)]))


def first_prompt(address: str) -> str:
    """The brief an agent of this machine got; empty where its transcript does not show it."""
    from .swarm_history import user_texts
    path = spent.transcript(address)
    if path is None:
        return ""
    harness = address.partition(":")[0]
    with rollout.open_transcript(path) as handle:
        for _, line in zip(range(2000), handle):
            for text in user_texts(harness, spent.event_of(line) or {}):
                # What a harness puts in front of the first prompt opens with a tag of its own.
                if text.strip() and not text.lstrip().startswith("<"):
                    return text
    return ""


def brief(old: spawn.Spawned, facts: Facts, until: float, folder: str = "", node: str = "", change=None) -> str:
    """The successor's first prompt; `folder` on machine `node` holds `change`, when it does not run where `old` did."""
    address = spawn_remote.qualify(old.address)
    back = f" It comes back at {subs.clock(until)}." if until else ""
    role = (f"It led the swarm, and you lead it now, with the whole role: staffing, direction, and the final report to "
            f"{facts.initiator or 'user'}, the task initiator.\n" if facts.lead else "")
    own = first_prompt(old.address)[:BRIEF_CHARS]
    home = spawn_remote.own_node()
    place = (f"subscription, on {node}, in {folder}: a checkout of its files as they were, uncommitted ones included (change "
             f"{change.id} on {change.base[:12]}). The rest of the swarm may work on {home}: hand code back as commits there "
             f"with `one-conv live code send {home}`. " if node else
             f"subscription, in the same folder, {old.cwd}, where its files are as it left them, uncommitted ones included. ")
    return (
        f"You take over from {address}, a member of swarm {facts.swarm_id}: its {old.harness} subscription ran out of "
        f"credit in the middle of the work.{back} It has stopped and will not touch this work again. You run on another "
        f"{place}Messages sent to it reach you.\n{role}"
        f"Catch up before you act:\n"
        # The tool first: it needs no approval, where a shell command can stop at a prompt nobody answers.
        f"1. Its conversation, which says what is done, decided and open. Use the one-conv tool: "
        f'read_conversation(query="{address if node else old.address}", namespace="local", limit={TURNS}), with a higher limit '
        f"for more. Only without that tool, run `one-conv local thread {address if node else old.address} --limit {TURNS} "
        f"--no-mark-read`; --raw shows its commands.\n"
        f"2. The state of the code: `git status`, `git diff`, `git log -5`.\n"
        f"3. The swarm's board topic: board_read(topic=\"{swarm.topic(facts.swarm_id)}\").\n"
        f"4. Commands it left running, which are yours now: `one-conv live checks`.\n"
        f"Do not start over what it finished, and do not undo what you would have done otherwise. Then tell "
        f"{'the team' if facts.lead else 'the lead'} in one message what you take up, and carry on.\n\n"
        + (f"The brief it had, which is yours now, except that you are not the one who was started with it:\n\n{own}" if own
           else "Its brief is the first turn of that conversation."))


def successor_name(old: str, harness: str) -> str:
    """The tmux session of a successor: its predecessor's name, then the harness that takes over."""
    return f"{old[:52].rstrip('-')}-by-{harness}"


def relieve(old: spawn.Spawned, facts: Facts, backups: list[swarm.Member], mode: str, until: float = 0.0,
            model_only: bool = False, timeout: float = 120.0) -> spawn.Spawned:
    """Start the successor of an agent of this machine and pass it the agent's messages; `NoRelief` when nobody can."""
    if not model_only:
        subs.observe(old.harness, until)
    known = subs.here()
    until = until or next((sub.until for sub in known if sub.harness == old.harness), 0.0)
    reasons = [subs.describe(sub) for sub in known if sub.state not in subs.USABLE]
    for member in ranked(old, backups, known, model_only):
        try:
            command = spawn.launch(member.harness, brief(old, facts, until), old.cwd, member.harness_args(), mode)
            if refusal := spawn.unaccepted_mode(member.harness, spawn.flags_of(command.argv)):
                raise RuntimeError(refusal)
            row, _ = spawn.start_agent(member.harness, command, old.cwd, successor_name(old.tmux, member.harness), timeout,
                                       old.by, facts.swarm_id)
        except spawn.NotRegistered as error:
            # It may sit on a prompt that nobody answers: the work goes to the next one.
            spawn.stop(error.row)
            reasons.append(f"{member.kind}: {error}")
        except (ValueError, RuntimeError, OSError) as error:
            reasons.append(f"{member.kind}: {error}")
        else:
            passed_on(old, row)
            return row
    raise NoRelief("; ".join(reasons) or "no other harness is installed")


def passed_on(old: spawn.Spawned, new: spawn.Spawned) -> None:
    """Record that `new` does the work of `old`, an agent of this machine, and gets its messages."""
    new.relieves = old.address
    with spawn.changing() as registry:
        if (current := registry.get(old.tmux)) and current.started == old.started:
            current.relieved_by = new.address
        if new.tmux in registry:
            registry[new.tmux].relieves = old.address


def reinstate(old: spawn.Spawned) -> None:
    """Give an agent of this machine its own messages again."""
    with spawn.changing() as registry:
        if (current := registry.get(old.tmux)) and current.started == old.started:
            current.relieved_by = ""


# --- on the watcher's machine ----------------------------------------------------------------------


def anywhere(old: spawn.Spawned, facts: Facts, backups: list[swarm.Member], mode: str, until: float,
             model_only: bool) -> spawn.Spawned:
    """The successor of `old`: on its own machine, where its files are, else on another one that has credit.

    `remote.Refused` when nobody can take over, `remote.Unreachable` when the agent's machine did not answer.
    """
    try:
        return spawn_remote.relieve(old, facts, backups, mode, until, model_only)
    except remote.Refused as error:
        if spawn_remote.split(old.tmux)[0]:
            # Only the machine itself can read the files, and it has nobody to hand them on.
            raise
        return _elsewhere(old, facts, backups, mode, until, str(error))


def _elsewhere(old: spawn.Spawned, facts: Facts, backups: list[swarm.Member], mode: str, until: float,
               here: str) -> spawn.Spawned:
    """A successor on another machine, in a checkout of the files as they are, uncommitted ones included."""
    from . import check, code, hubclient, nodes
    try:
        hub = hubclient.configured()
        online = [row["node"] for row in nodes.listed(hub) if row.get("online") and row["node"] != hub.node] if hub else []
        repo = check.repo_at(old.cwd) if online else None
    except (hubclient.HubUnavailable, hubclient.HubRefused, check.CheckError) as error:
        raise remote.Refused(f"{here}; and not on another machine: {error}") from None
    if not online:
        raise remote.Refused(here)
    with ThreadPoolExecutor(max_workers=len(online)) as pool:
        known = dict(zip(online, pool.map(lambda node: spawn_remote.subscriptions(node, timeout=90), online)))
    change, reasons = None, [here]
    for node, left in known.items():
        for member in ranked(old, backups, left):
            try:
                change = change or check.from_working_tree(repo, f"work of {old.address}")
                folder = code.send(node, old.cwd, change.id, checkout=True)["dir"]
                text = brief(old, facts, until, folder, node, change)
                row = spawn_remote.start(node, member.harness, member.harness_args(), text, folder, mode, old.by,
                                         facts.swarm_id, successor_name(old.tmux, member.harness), 120.0)
            except (remote.Unreachable, RuntimeError, OSError) as error:
                reasons.append(f"{member.kind} on {node}: {error}")
                continue
            passed_on(old, row)
            return row
    raise remote.Refused("; ".join(reasons))


# --- requests between machines --------------------------------------------------------------------


def handle(request: dict, old: spawn.Spawned) -> dict:
    """`agent-relieve`: the watcher's machine asks the one an agent runs on to replace it, or to reinstate it."""
    if request.get("reinstate"):
        reinstate(old)
        return {}
    facts = Facts(str(request.get("swarm") or ""), bool(request.get("lead")), str(request.get("initiator") or ""))
    backups = [swarm.parse_member(spec) for spec in request.get("backups") or [] if isinstance(spec, str)]
    row = relieve(old, facts, backups, str(request.get("mode") or "yolo"), float(request.get("until") or 0),
                  bool(request.get("model_only")))
    return {"tmux": row.tmux, "started": row.started, "harness": row.harness, "model": row.model, "cwd": row.cwd,
            "address": spawn_remote.qualify(row.address), "by": row.by, "swarm": row.swarm,
            "relieves": spawn_remote.qualify(old.address)}
