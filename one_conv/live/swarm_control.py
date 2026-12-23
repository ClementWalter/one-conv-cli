"""Pausing, resuming and stopping a whole swarm, on every machine it reached.

A swarm belongs to no machine: each one acts on the members it runs and names the machines and
sub-swarms it knows of, and whoever asked follows them until nobody new turns up. A sub-swarm, one a
member started, goes with the swarm.

A paused agent keeps its session and its memory of the work: its process and the commands it runs are
frozen where they are, and messages to it are held until it is resumed. Two kinds of agent also have
their turn interrupted, with Escape, which approves nothing: Codex, whose turn may run in a daemon
that other sessions share, and an agent started without a process between it and tmux, which cannot
be frozen itself. Of the latter only the commands are frozen, so a timer can wake it: the swarm's
watcher pauses it again.
"""

import logging
import signal
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import held, hubclient, nodes, remote, router, slots, spawn, spawn_remote, swarm

logger = logging.getLogger(__name__)

PAUSE, RESUME, STOP = "agent-pause", "agent-resume", "agent-stop"
KINDS = {"pause": PAUSE, "resume": RESUME, "stop": STOP}
# Every harness shows it while a turn runs, and some report no status.
WORKING = "esc to interrupt"
PRESSES = 3
# A harness needs a moment to end its turn; a second Escape on an idle one opens its history.
SETTLE_SECONDS = 2.0
WORKERS = 8


# --- on the machine the agents run on -------------------------------------------------------------


def _is_working(row: spawn.Spawned) -> bool:
    session = next((s for s in router.running(row.harness) if s.address == row.address), None)
    return bool(session and held.is_busy(session)) or WORKING in spawn.screen(row.tmux).lower()


def _interrupt(row: spawn.Spawned) -> bool:
    """End the agent's turn; whether there was one."""
    was_working = False
    for _ in range(PRESSES):
        if not _is_working(row):
            break
        was_working = True
        spawn.press(row.tmux, "Escape")
        time.sleep(SETTLE_SECONDS)
    return was_working


def _targets(row: spawn.Spawned) -> list[spawn.Process]:
    """What can be frozen of an agent: all of it, or only the commands it runs."""
    return [process for process in spawn.below(row.tmux) if row.held or not process.has_terminal]


def _is_interrupted(row: spawn.Spawned) -> bool:
    """Whether pausing the agent ends its turn, instead of freezing it in the middle."""
    return row.harness == "codex" or not row.held


def _pause(row: spawn.Spawned, again: bool = False) -> bool:
    """Pause one agent; `again` only quiets one that is paused already, and never one resumed meanwhile."""
    if not spawn.tmux_taken(row.tmux):
        return False
    # Recorded first, so that no message starts a new turn while this one ends.
    with spawn.changing() as registry:
        current = registry.get(row.tmux)
        if current is None or (again and not current.paused):
            return True
        current.paused = current.paused or time.time()
    # Keys sent to a frozen agent would all arrive at once when it is resumed.
    if row.held and any(process.is_frozen for process in spawn.below(row.tmux)):
        return True
    was_working = _interrupt(row) if _is_interrupted(row) else _is_working(row)
    # Under both locks, so that no command is frozen while it holds one and blocks every other agent.
    with slots.quiet(), spawn.changing() as registry:
        if (current := registry.get(row.tmux)) and current.paused:
            current.interrupted |= was_working
            spawn.signal_all(_targets(row), signal.SIGSTOP)
    return True


def _resume(row: spawn.Spawned) -> bool:
    if not spawn.tmux_taken(row.tmux):
        return False
    with spawn.changing() as registry:
        spawn.signal_all(_targets(row), signal.SIGCONT)
        current = registry.get(row.tmux)
        if current is None or not current.paused:
            return True
        paused, was_interrupted = current.paused, current.interrupted
        current.paused, current.interrupted = 0.0, False
    if was_interrupted and row.address:
        text = f"The pause of swarm {row.swarm} is over, after {nodes.age(time.time() - paused)}. "
        text += ("`one-conv live pause` is what interrupted your turn, with Escape. Nobody rejected your work, and your task is "
                 "unchanged: take it up where you stopped. The command you were waiting for may have been ended, so check before "
                 "you run it again. Commands in the background go on from where they were." if _is_interrupted(row) else
                 "Your process and your commands were frozen meanwhile. Carry on with your task. If a request or a command "
                 "failed because of the gap, try it again.")
        try:
            router.send(row.address, text, None, "swarm-control", reply="none")
        except (router.LiveError, RuntimeError, OSError) as error:
            logger.warning("%s is resumed but could not be told: %s", row.address, error)
    return True


def _do(kind: str, row: spawn.Spawned, again: bool) -> bool:
    if kind == PAUSE:
        return _pause(row, again)
    return _resume(row) if kind == RESUME else spawn.stop(row)


def family(swarm_id: str, registry: dict[str, spawn.Spawned]) -> list[str]:
    """The swarm, then the sub-swarms its members started as far as this machine knows."""
    found = [swarm_id]
    for known in found:
        members = {spawn_remote.qualify(row.address) for row in swarm.members_of(known, registry) if row.address}
        found += dict.fromkeys(row.swarm for row in registry.values()
                               if row.swarm and row.swarm not in found and spawn_remote.qualify(row.by) in members)
    return found


def members_here(swarm_id: str, registry: dict[str, spawn.Spawned]) -> tuple[list[spawn.Spawned], list[str]]:
    """Every row this machine has of the swarm and its sub-swarms, and their ids."""
    swarms = family(swarm_id, registry)
    return list({row.tmux: row for name in swarms for row in swarm.members_of(name, registry)}.values()), swarms


def handle(request: dict, sender: str = "") -> dict:
    """Act on the swarm's members that run here."""
    kind, again, registry = request["kind"], bool(request.get("again")), spawn.load_registry()
    spawn.claim_addresses(registry, router.list_all)
    rows, swarms = members_here(str(request["swarm"]), registry)
    here = [row for row in rows if not spawn_remote.split(row.tmux)[0]]
    if kind == PAUSE:
        # A box with nobody at work powers off, which would end its paused agents.
        spawn_remote.mark_active()
    if kind != STOP and not again:
        with spawn.changing() as current:
            for row in rows:
                if spawn_remote.split(row.tmux)[0] and row.tmux in current:
                    current[row.tmux].paused = (current[row.tmux].paused or time.time()) if kind == PAUSE else 0.0
    with ThreadPoolExecutor(WORKERS) as pool:
        running = list(pool.map(lambda row: _do(kind, row, again), here))
    node = spawn_remote.own_node()
    # The machine a member was started from knows every machine its swarm reached.
    starters = {row.by.partition("/")[0] for row in rows if "/" in row.by}
    return {"node": node, "swarms": swarms,
            "stopped": [{"tmux": row.tmux, "node": node, "started": row.started, "address": spawn_remote.qualify(row.address, node),
                         "was_running": was_running} for row, was_running in zip(here, running, strict=True)],
            "elsewhere": sorted(({spawn_remote.split(row.tmux)[0] for row in rows} | starters) - {"", node})}


# --- on the machine that asks ---------------------------------------------------------------------


@dataclass
class Outcome:
    """What was done, to whom, and which machines did not do it, by machine and swarm."""

    agents: list[dict] = field(default_factory=list)
    failed: dict[tuple[str, str], str] = field(default_factory=dict)


def reach(swarm_id: str) -> tuple[list[spawn.Spawned], set[str], list[str]]:
    """What this machine knows of a swarm: its members here, the other machines to ask, and its ids.

    When it knows of no member, every machine online on the relay is one to ask.
    """
    registry = spawn.load_registry()
    spawn.claim_addresses(registry, router.list_all)
    rows, swarms = members_here(swarm_id, registry)
    far = {spawn_remote.split(row.tmux)[0] for row in rows} | {row.by.partition("/")[0] for row in rows if "/" in row.by}
    if not rows and (hub := hubclient.configured()):
        far = {row["node"] for row in nodes.listed(hub) if row.get("online")}
    return [row for row in rows if not spawn_remote.split(row.tmux)[0]], far - {"", spawn_remote.own_node()}, swarms


def _ask(kind: str, node: str, swarm_id: str, again: bool) -> tuple[dict, str]:
    """One machine's answer, or why it did not do it."""
    fields = {"swarm": swarm_id, **({"again": True} if again else {})}
    if node == spawn_remote.own_node():
        return handle({"kind": kind, **fields}), ""
    # Taken before asking: an agent started there meanwhile keeps its pointer for the next stop.
    known = spawn_remote.pointers(node, swarm_id)
    try:
        answer = remote.call(node, kind, timeout=spawn_remote.ASK_SECONDS, **fields)
    except remote.Gone:
        answer = {}
    except (remote.Unreachable, remote.Refused) as error:
        return {}, str(error)
    done = [{**item, "node": node, "tmux": f"{node}:{item['tmux']}"} for item in answer.get("stopped", [])
            if isinstance(item, dict) and item.get("tmux")]
    if kind == STOP:
        spawn_remote.forget({**known, **{item["tmux"]: item.get("started") for item in done}})
    return {**answer, "stopped": done}, ""


def act(kind: str, swarm_id: str, again: bool = False) -> Outcome:
    """Pause, resume or stop the swarm and its sub-swarms on every machine they reached.

    `again` is for whoever keeps a swarm paused: it quiets the agents still paused and changes nothing else.
    """
    own, result = spawn_remote.own_node(), Outcome()
    _, far, _ = reach(swarm_id)
    # Machines asked only because nobody here knows where the swarm runs; most have nothing to do with it.
    guesses = set() if swarm.members_of(swarm_id, spawn.load_registry()) else {(node, swarm_id) for node in far}
    asked: set[tuple[str, str]] = set()
    wave = {(own, swarm_id), *((node, swarm_id) for node in far)}
    while wave:
        machines = {node for node, _ in asked}
        for node, name in sorted(wave):
            if node not in machines and len(machines - {own}) >= spawn_remote.MAX_NODES:
                result.failed[node, name] = f"not asked: the swarm spreads over more than {spawn_remote.MAX_NODES} machines"
            machines.add(node)
        todo = sorted(wave - result.failed.keys())
        asked |= wave
        with ThreadPoolExecutor(WORKERS) as pool:
            answers = list(pool.map(lambda pair: _ask(kind, *pair, again), todo))
        wave = set()
        for (node, name), (answer, why) in zip(todo, answers, strict=True):
            if why:
                result.failed[node, name] = why
                continue
            result.agents += answer["stopped"]
            swarms = {name, *answer.get("swarms", [])}
            named = {(there, found) for there in answer.get("elsewhere", []) for found in swarms}
            guesses -= named
            wave |= named
        wave -= asked
    for pair in guesses:
        result.failed.pop(pair, None)
    return result


def is_paused(swarm_id: str) -> bool:
    return any(row.paused for row in swarm.members_of(swarm_id, spawn.load_registry()))
