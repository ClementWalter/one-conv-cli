"""Agents `live spawn` started on other machines of the relay.

The machine an agent runs on owns it: its bridge answers the requests of `handle` (start an agent in
tmux, stop it, show its screen, press Escape, list what runs), and its `spawned.json` is the truth.
The machine that asked keeps a pointer row named `NODE:session` in its own `spawned.json`, brought up
to date with every answer. Requests only ever touch tmux sessions that `live spawn` recorded there,
and name an agent by its session and start time together: a session name is used again once free,
and a pointer to the agent that had it before must not reach the one that has it now.

No answer says nothing about an agent: `remote.Unreachable` is a network cut, a stopped bridge or a
machine that is off, and its members are kept. Only the machine's own answer, or the relay saying
the node is gone, ends one.
"""

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import remote, router, slots, spawn, spent
from .model import live_home

if TYPE_CHECKING:
    from . import relief, subs, swarm

logger = logging.getLogger(__name__)

# A listing, a stop or a key press is answered in seconds; longer means the machine is cut off.
ASK_SECONDS = 20.0
# What a start takes on top of the wait for registration: the relay's round trip and the first-turn check.
START_MARGIN = 45.0
MAX_START_WAIT = 600.0
# Lines of each screen a listing carries: the relay caps an answer, and a prompt sits in the footer.
LISTED_LINES = 12
SCREEN_LINES = 60
LINE_CHARS = 240
# The only key a request may press: it refuses a prompt and approves nothing.
KEYS = ("Escape",)
TMUX_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Machines a swarm may spread over before following its hires stops.
MAX_NODES = 16
# Variables an agent's start may be made to depend on, and what a name looks like.
MAX_NEEDS = 16
VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
# How long the machine that registered a box gets to wake it and give it its variables again.
RESTORE_SECONDS = 300.0
# A reading of every harness's usage, then a few starts one after another.
RELIEF_SECONDS = 540.0
# A machine's own words about an agent's login are built from fixed text; anything longer is not that.
TROUBLE_CHARS = 400
# A machine's sentence on a mode it cannot start alone is shown whole, a stranger's text is not.
REFUSAL_CHARS = 800


def own_node() -> str:
    """This machine's name on the relay; empty without one."""
    return router.node_name() or ""


def qualify(address: str, node: str | None = None) -> str:
    """`NODE/harness:id`, the form every machine on the relay can write to; unchanged without a relay."""
    node = own_node() if node is None else node
    return address if not address or "/" in address or not node else f"{node}/{address}"


def local_address(address: str) -> str:
    """The address without this machine's own `NODE/` prefix."""
    node, sep, rest = address.partition("/")
    return rest if sep and node == own_node() else address


def split(name: str) -> tuple[str, str]:
    """(node, tmux session) of a recorded name; the node is empty for an agent on this machine."""
    node, sep, session = name.partition(":")
    return (node, session) if sep else ("", name)


@dataclass
class Look:
    """What an agent's tmux session shows."""

    running: bool
    attached: bool = False
    # Empty for an agent on another machine unless asked for: a screen may show what must not travel.
    screen: str = ""
    # Changes whenever the pane does.
    mark: str = ""
    # The screen ends on a prompt that Escape refuses.
    prompt: bool = False
    # `spawn.turn_trouble` of the screen: why the agent cannot take a turn.
    trouble: str = ""
    # Its subscription refused its last turn: when that ends, 0 when nothing says; None while it has credit.
    spent: float | None = None
    # Only its model's own limit did.
    model_only: bool = False
    # A turn runs.
    busy: bool = False


def look(name: str, lines: int = SCREEN_LINES, harness: str = "", address: str = "") -> Look:
    """What tmux session `name` of this machine, running `harness`, shows now."""
    if not spawn.tmux_taken(name):
        return Look(False)
    text = spawn.screen(name, lines=SCREEN_LINES)
    shown = "\n".join(line[:LINE_CHARS] for line in text.splitlines()[-lines:]) if lines else ""
    credit = spent.of(harness, address, text) if harness else None
    return Look(True, spawn.attached(name), shown, hashlib.sha1(text.encode()).hexdigest(), spawn.waits_on_prompt(text),
                spawn.turn_trouble(harness, text), credit and credit.until, bool(credit and credit.model_only),
                spawn.turn_runs(text))


# --- on the machine the agents run on -------------------------------------------------------------


def server_variables() -> set[str]:
    """The names of the variables this machine's tmux server gives a new session; no value is read."""
    listed = subprocess.run("tmux show-environment -g 2>/dev/null | cut -d= -f1", shell=True, capture_output=True,
                            text=True, check=False)
    return set(listed.stdout.split())


def _active_path() -> Path:
    return live_home() / "swarm-active"


def active_ago(now: float | None = None) -> float | None:
    """Seconds since a swarm's watcher last said its members here are needed; None when none ever did.

    A member that waits for a teammate is idle, yet its machine must stay on while its swarm works,
    and so must one whose queue has commands: they can belong to another machine's agent.
    """
    try:
        if slots.tickets():
            return 0.0
    except slots.SlotError:
        pass
    try:
        return max(0.0, (now or time.time()) - _active_path().stat().st_mtime)
    except OSError:
        return None


def mark_active() -> None:
    path = _active_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def _same_agent(row: spawn.Spawned, request: dict) -> bool:
    """Whether `row` is the agent the request means: a request that gives a start time means that one only."""
    return request.get("started") is None or row.started == request["started"]


@contextmanager
def _recorded(request: dict) -> Iterator[spawn.Spawned]:
    """The agent of this machine a request names, held while the caller acts on its session.

    Refused for anything `live spawn` did not start here. The registry stays locked meanwhile, so
    the session cannot end and its name go to another agent before the action.
    """
    name = str(request.get("tmux") or "")
    with spawn.changing() as registry:
        row = registry.get(name)
        if row is None or split(name)[0]:
            raise remote.Refused(f"{name or 'no session'} was not started by `live spawn` on {own_node()}")
        if not _same_agent(row, request):
            raise remote.Refused(f"{name} on {own_node()} is another agent now: the one this request means has ended")
        yield row


def _start(request: dict, sender: str) -> dict:
    harness, node = request.get("harness"), own_node()
    if harness not in spawn.SPAWNABLE:
        raise remote.Refused(f"cannot start {harness!r} sessions: use one of {', '.join(spawn.SPAWNABLE)}")
    brief = request.get("brief")
    if not isinstance(brief, str) or not brief.strip():
        raise ValueError("agent-start needs a brief")
    args = request.get("args") or []
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise ValueError("agent-start takes args as a list of strings")
    name = str(request.get("tmux") or "")
    if name and not TMUX_NAME.fullmatch(name):
        raise ValueError(f"{name!r} is not a tmux session name")
    for program in ("tmux", spawn.HARNESS_CLI[harness]):
        if not shutil.which(program):
            raise remote.Refused(f"`{program}` is not installed on {node}: `one-conv live box check {node} --repair` installs it")
    cwd = os.path.expanduser(str(request.get("cwd") or "~"))
    if not os.path.isdir(cwd):
        raise remote.Refused(f"{cwd} is not a folder on {node}")
    needs = request.get("needs") or []
    if not isinstance(needs, list) or len(needs) > MAX_NEEDS or not all(
            isinstance(name, str) and VARIABLE.fullmatch(name) for name in needs):
        raise ValueError("agent-start takes needs as a list of variable names")
    if needs and (lost := sorted(set(needs) - server_variables())):
        # A request can wait on the relay across a restart of this machine, which empties its tmux server.
        raise remote.Refused(f"{node} lost the variables {', '.join(lost)}: its tmux server restarted since it was given "
                             f"them. `one-conv live box check {node} --repair` gives them again.")
    try:
        command = spawn.launch(harness, brief, cwd, args, str(request.get("mode") or "ask"))
    except (ValueError, KeyError) as error:
        raise remote.Refused(str(error)) from None
    if refusal := spawn.unaccepted_mode(harness, spawn.flags_of(command.argv), node):
        raise remote.Refused(refusal)
    wait = request.get("wait")
    wait = 120.0 if wait is None else max(0.0, min(float(wait), MAX_START_WAIT))
    started = request.get("started")
    if started is not None and not isinstance(started, (int, float)):
        raise ValueError("agent-start takes started as a time")
    try:
        row, session = spawn.start_agent(harness, command, cwd, name or spawn.tmux_name(harness, cwd, spawn.tmux_taken),
                                         wait, str(request.get("by") or sender), str(request.get("swarm") or ""),
                                         exact_name=bool(name), started=started)
    except spawn.NotRegistered as error:
        if trouble := spawn.turn_trouble(harness, error.screen):
            # A harness that asks for its login before it registers never will: nothing is left running.
            spawn.stop(error.row)
            raise remote.Refused(f"{trouble.replace('on this machine', f'on {node}')}. The agent was stopped.") from None
        # The agent stays recorded here: whoever asked can stop it, or take it once it registers.
        return {"node": node, "tmux": error.row.tmux, "started": error.row.started, "address": "",
                "state": "running" if error.running else "exited", "screen": error.screen[-4000:],
                "error": str(error).replace(" but ", f" on {node} but ", 1)}
    except spawn.NoTurn as error:
        raise remote.Refused(str(error).replace("on this machine", f"on {node}")) from None
    except (RuntimeError, OSError) as error:
        raise remote.Refused(str(error)) from None
    return {"node": node, "tmux": row.tmux, "started": row.started, "address": qualify(session.address, node),
            "state": "registered", "screen": ""}


def _members(swarm_id: str, registry: dict[str, spawn.Spawned]) -> list[spawn.Spawned]:
    from . import swarm
    return swarm.members_of(swarm_id, registry) if swarm_id else list(registry.values())


def _stop(request: dict, sender: str) -> dict:
    if request.get("swarm"):
        return _on_swarm(request, sender)
    registry = spawn.load_registry()
    spawn.claim_addresses(registry, router.list_all)
    node, stopped, address = own_node(), [], str(request.get("address") or "")
    if address:
        # Whoever did not start the agent knows its address only.
        rows = [row for row in registry.values() if row.address and qualify(row.address, node) == qualify(address, node)]
    else:
        rows = [row for row in [registry.get(str(request.get("tmux") or ""))] if row and _same_agent(row, request)]
    for row in rows:
        if not split(row.tmux)[0]:
            stopped.append({"tmux": row.tmux, "started": row.started, "address": qualify(row.address, node),
                            "was_running": spawn.stop(row)})
    return {"node": node, "stopped": stopped}


def _on_swarm(request: dict, sender: str) -> dict:
    from . import swarm_control
    if not re.fullmatch(r"[0-9a-f]{6}", str(request.get("swarm") or "")):
        raise ValueError(f"no swarm id: {request.get('swarm')!r}")
    return swarm_control.handle(request, sender)


def _describe(row: spawn.Spawned, node: str, lines: int) -> dict:
    there = split(row.tmux)[0]
    if there:
        return {"tmux": row.tmux, "node": there, "swarm": row.swarm}
    seen = look(row.tmux, lines, row.harness, row.address)
    return {"tmux": row.tmux, "node": node, "harness": row.harness, "cwd": row.cwd, "address": qualify(row.address, node),
            "by": row.by, "started": row.started, "swarm": row.swarm, "running": seen.running, "attached": seen.attached,
            "screen": seen.screen, "mark": seen.mark, "prompt": seen.prompt, "model": row.model,
            "relieved_by": qualify(row.relieved_by, node), "relieves": qualify(row.relieves, node),
            "spent": seen.spent, "model_only": seen.model_only, "busy": seen.busy,
            "trouble": seen.trouble.replace("on this machine", f"on {node}")}


def described(tokens: bool = False) -> list[dict]:
    """Every agent this machine tracks, as `live org` draws it: what is empty is left out, since answers are bounded."""
    from .swarm_history import tokens_of
    registry, node = spawn.load_registry(), own_node()
    spawn.claim_addresses(registry, router.list_all)
    found = []
    for row in registry.values():
        told = {**_describe(row, node, 0), "by": qualify(row.by, node), "lead": row.lead, "role": row.role, "paused": row.paused}
        if tokens and row.address and not split(row.tmux)[0]:
            told["tokens"] = tokens_of(row.address)
        # A refusal that named no reset is a 0 that says something; a machine without a relay has no name.
        found.append({key: value for key, value in told.items()
                      if (value or key == "node" or (key == "spent" and value is not None)) and key not in ("mark", "cwd")})
    return found


def _list(request: dict, sender: str) -> dict:
    if request.get("org"):
        return {"node": own_node(), "rows": described(bool(request.get("tokens")))}
    swarm_id = str(request.get("swarm") or "")
    lines = max(0, min(int(request.get("lines") or 0), LISTED_LINES))
    if request.get("active"):
        mark_active()
    registry = spawn.load_registry()
    spawn.claim_addresses(registry, router.list_all)
    node = own_node()
    return {"node": node, "rows": [_describe(row, node, lines) for row in _members(swarm_id, registry)],
            "active_ago": active_ago()}


def _screen(request: dict, sender: str) -> dict:
    with _recorded(request) as row:
        seen = look(row.tmux, max(1, min(int(request.get("lines") or SCREEN_LINES), SCREEN_LINES)))
    return {"running": seen.running, "attached": seen.attached, "screen": seen.screen}


def _press(request: dict, sender: str) -> dict:
    key = request.get("key")
    if key not in KEYS:
        raise remote.Refused(f"only {', '.join(KEYS)} can be pressed in an agent's session, not {key!r}")
    with _recorded(request) as row:
        spawn.press(row.tmux, spawn.refusal(spawn.screen(row.tmux, SCREEN_LINES)))
    return {}


def _check(request: dict, sender: str) -> dict:
    """Whether a start of `harness` in `mode` would wait for a person here, asked before anything is sent or started."""
    harness, args = request.get("harness"), request.get("args") or []
    if harness not in spawn.SPAWNABLE:
        raise remote.Refused(f"cannot start {harness!r} sessions: use one of {', '.join(spawn.SPAWNABLE)}")
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise ValueError("agent-check takes args as a list of strings")
    try:
        flags = [*spawn.mode_flags(harness, str(request.get("mode") or "ask")), *args]
    except (ValueError, KeyError) as error:
        raise remote.Refused(str(error)) from None
    return {"node": own_node(), "refusal": spawn.unaccepted_mode(harness, flags, own_node())}


def _relieve(request: dict, sender: str) -> dict:
    """Not under the registry's lock: the successor is recorded while it starts."""
    from . import relief
    with _recorded(request) as row:
        pass
    try:
        return relief.handle(request, row)
    except relief.NoRelief as error:
        raise remote.Refused(f"nobody on {own_node()} can take over: {error}") from None


def _subscriptions(request: dict, sender: str) -> dict:
    from . import subs
    return {"node": own_node(), "subscriptions": [asdict(sub) for sub in subs.here()]}


def _harness_install(request: dict, sender: str) -> dict:
    """Installs a coding tool for this user, connected to the one-conv on disk here."""
    from . import harnesses
    from .service import LAUNCHER
    harness = request.get("harness")
    if harness not in spawn.SPAWNABLE:
        raise remote.Refused(f"{harness!r} is no coding tool one-conv starts")
    result = subprocess.run([str(LAUNCHER), "live", "install", "--harness", harness, "--yes", "--json"], capture_output=True,
                            text=True, check=False, stdin=subprocess.DEVNULL, timeout=harnesses.INSTALL_SECONDS)
    if result.returncode:
        raise remote.Refused(result.stderr.strip().removeprefix("Error: ")[-500:] or f"{harness} was not installed")
    return json.loads(result.stdout)


HANDLERS = {"agent-start": _start, "agent-stop": _stop, "agents": _list, "agent-screen": _screen, "agent-press": _press,
            "agent-check": _check, "agent-pause": _on_swarm, "agent-resume": _on_swarm,
            "agent-relieve": _relieve, "subscriptions": _subscriptions,
            "harness-install": _harness_install}


def handle(request: dict, sender: str) -> dict:
    """Answer one agent request on this machine: `remote.Refused` for a no, ValueError for a request it cannot read."""
    handler = HANDLERS.get(request.get("kind"))
    if handler is None:
        raise ValueError(f"unknown agent request {request.get('kind')!r}")
    return handler(request, sender)


# --- on the machine that asks ---------------------------------------------------------------------


def pointers(node: str, swarm_id: str = "") -> dict[str, float]:
    """Name -> start time of this machine's pointer rows for `node`, of one swarm or of all."""
    return {name: row.started for name, row in spawn.load_registry().items()
            if split(name)[0] == node and (not swarm_id or row.swarm == swarm_id)}


def forget(pointers: dict[str, float]) -> None:
    """Drop pointer rows, each only while it still names the agent it did; the agents are not touched."""
    with spawn.changing() as registry:
        for name, started in pointers.items():
            if name in registry and registry[name].started == started:
                del registry[name]


# What a machine's refusal says when the harness's login is the reason.
LOGIN_REFUSAL = re.compile(r"has no login on|login was refused on")
VARIABLES_LOST = re.compile(r" lost the variables ")


def renewal(node: str, harness: str) -> str:
    """Where the login `harness` uses on `node` comes from, and what brings a working one back.

    A box gets its tokens from 1Password references kept by the machine that registered it: this one
    names the variable and its reference, another machine says where to look.
    """
    from . import box
    item, names = box.load().get(node), spawn.LOGIN_VARIABLES.get(harness, ())
    name = next((name for name in names if item is not None and name in item.env), "")
    repair = f"`one-conv live box check {node} --repair`"
    if name:
        account = f" in 1Password account {item.op_account}" if item.op_account else ""
        return (f"{node} gets {name} from {item.env[name]}{account}: if that secret expired or was revoked, renew it "
                f"there; then {repair} gives the box its value again.")
    return (f"A box gets {' or '.join(names) or 'its token'} from a 1Password reference kept by the machine that "
            f"registered it (`one-conv live box ls` there): renew that secret if it expired or was revoked, then run "
            f"{repair} on that machine.")


# Per machine registered elsewhere: the variable names its keeper last said it was given.
_given: dict[str, list[str]] = {}


def unaccepted_mode(node: str, harness: str, args: list[str], mode: str, create: bool = False, ask: bool = True) -> str:
    """Why `harness` started in `mode` on `node` would wait for a person; empty when it would not, or when nothing says yet.

    A machine `create` would rent takes over what the user accepted on the machine that sets it up:
    this one, or the broker. The broker, and a machine that is on, answer for themselves when `ask`.
    A machine that is off, or that runs an older one-conv, answers at the start, which it refuses
    before anything runs.
    """
    from . import box, box_create, hubclient, nodes
    try:
        warnings = spawn.mode_warnings(harness, [*spawn.mode_flags(harness, mode), *args])
    except (ValueError, KeyError):
        return ""  # `spawn.launch` refuses that mode in its own words.
    if not warnings:
        return ""
    try:
        row = next((row for row in nodes.listed(box_create.relay()) if row["node"] == node), None)
    except (box.BoxError, hubclient.HubUnavailable, hubclient.HubRefused, OSError):
        return ""
    if row is None and box.load().get(node) is None:
        if not create:
            return ""  # Not a machine at all: the plan says so.
        if not ask or box_create.logged_in():
            refusal = spawn.unaccepted_mode(harness, list(warnings), own_node() or "this machine")
            return refusal and f"{node} would be a new machine, allowed what this one is. {refusal}"
        try:
            asked = remote.broker()
        except (remote.Unreachable, remote.Refused):
            return ""
    else:
        asked = node if ask and row is not None and row.get("online") else ""
    if not asked:
        return ""
    try:
        answer = remote.call(asked, "agent-check", timeout=ASK_SECONDS, harness=harness, args=args, mode=mode)
    except (remote.Unreachable, remote.Refused, hubclient.HubUnavailable, hubclient.HubRefused, OSError, ValueError):
        return ""
    refusal = answer.get("refusal")
    return refusal[:REFUSAL_CHARS] if isinstance(refusal, str) else ""


def needed(node: str) -> list[str]:
    """The variables `node` was given, which an agent there must find; none when nobody said which."""
    from . import box
    item = box.load().get(node)
    names = sorted(item.env) if item is not None else _given.get(node, [])
    logins = {name for names_of in spawn.LOGIN_VARIABLES.values() for name in names_of}
    valid = [name for name in names if isinstance(name, str) and VARIABLE.fullmatch(name)]
    # A machine takes MAX_NEEDS names: the ones a harness logs in with are never the ones left out.
    return sorted(valid, key=lambda name: name not in logins)[:MAX_NEEDS]


def restore(node: str) -> bool:
    """Give `node` the variables it lost; False when nothing changed there, so asking again is no use.

    A box of this machine is given them here. For any other one the machine that registered it is
    asked, and True says only that it took the request. `box.BoxError` when a value cannot be read.
    """
    from . import box
    item = box.load().get(node)
    if item is not None:
        return box.ensure_env(item)
    try:
        answer = remote.call(remote.broker(node), "box-start", timeout=RESTORE_SECONDS, name=node)
    except (remote.Unreachable, remote.Refused):
        return False
    _given[node] = list(answer.get("env") or [])
    return True


def start(node: str, harness: str, args: list[str], brief: str, cwd: str, mode: str, by: str, swarm_id: str,
          name: str, timeout: float) -> spawn.Spawned:
    """Start an agent in tmux session `name` on `node` and record its pointer row.

    A machine that lost its variables, or whose agent came up without its login, is given them
    again and asked once more. `spawn.NameTaken` when this machine already points at an agent of
    that name there; `spawn.NotRegistered` when it runs there but did not register;
    `remote.Refused` when the machine said no (nothing runs), with what to renew when the
    harness's login is the reason; `remote.Unreachable` when it did not answer: the row is kept,
    since the agent may have started, and the next listing of that machine settles it.
    """
    from . import box
    try:
        return _start_once(node, harness, args, brief, cwd, mode, by, swarm_id, name, timeout)
    except remote.Refused as error:
        refusal = str(error)
        lost, login = VARIABLES_LOST.search(refusal), LOGIN_REFUSAL.search(refusal)
        if not lost and not login:
            raise
    try:
        if restore(node):
            logger.info("%s was given its variables again; starting %s there once more", node, harness)
            return _start_once(node, harness, args, brief, cwd, mode, by, swarm_id, name, timeout)
    except box.BoxError as error:
        raise remote.Refused(f"{refusal} They could not be given again: {error}") from None
    except remote.Refused as error:
        refusal = str(error)
        login = LOGIN_REFUSAL.search(refusal)
    raise remote.Refused(f"{refusal} {renewal(node, harness)}" if login else refusal)


def _start_once(node: str, harness: str, args: list[str], brief: str, cwd: str, mode: str, by: str, swarm_id: str,
                name: str, timeout: float) -> spawn.Spawned:
    row = spawn.Spawned(f"{node}:{name}", harness, cwd, "", by, time.time(), None, swarm_id, model=spawn.model_in(args))
    with spawn.changing() as registry:
        if row.tmux in registry:
            raise spawn.NameTaken(f"an agent is recorded as {row.tmux} already: pick another session name")
        registry[row.tmux] = row
    try:
        answer = remote.call(node, "agent-start", timeout=timeout + START_MARGIN, harness=harness, args=args, brief=brief,
                             cwd=cwd, mode=mode, by=by, swarm=swarm_id, tmux=name, wait=timeout, started=row.started,
                             needs=needed(node))
    except remote.Unreachable:
        raise
    except Exception:
        forget({row.tmux: row.started})
        raise
    row.address = str(answer.get("address") or "")
    with spawn.changing() as registry:
        # A listing may have dropped the row while the machine was still starting the agent. A row of
        # another start time is a later agent of that name: this answer came after its own agent ended.
        current = registry.get(row.tmux)
        if current is None or current.started == row.started:
            registry[row.tmux] = row
    if answer.get("state") != "registered":
        raise spawn.NotRegistered(row, timeout, answer.get("state") == "running", str(answer.get("screen") or ""),
                                  where=f" on {node}")
    return row


def stop(row: spawn.Spawned) -> bool:
    """End the agent a pointer row names and forget the row; False when it had already ended.

    A machine that is gone from the relay has no agent left. `remote.Unreachable` or
    `remote.Refused` otherwise: the row is kept, the agent may still run.
    """
    node, name = split(row.tmux)
    try:
        answer = remote.call(node, "agent-stop", timeout=ASK_SECONDS, tmux=name, started=row.started)
    except remote.Gone:
        answer = {}
    forget({row.tmux: row.started})
    return any(item.get("was_running") for item in answer.get("stopped", []))


def _pointer(name: str, item: dict) -> spawn.Spawned:
    """This machine's row for an agent as its own machine describes it."""
    def text(key: str) -> str:
        return str(item.get(key) or "")
    return spawn.Spawned(name, text("harness"), text("cwd"), text("address"), text("by"), float(item.get("started") or 0.0),
                         None, text("swarm"), model=text("model"), relieved_by=text("relieved_by"), relieves=text("relieves"))


def _reconcile(node: str, known: dict[str, float], listed: list[dict]) -> None:
    """Make this machine's pointer rows for `node` match what `node` said runs there.

    `known` are the pointers as they were before `node` was asked: only those can have ended, a row
    recorded since belongs to a start the listing was too early to see. When one of them is gone by the
    time the answer arrives, it was stopped from here while `node` was asked: the listing is older than
    that stop and adds no row, since it may name an agent the stop ended.
    """
    with spawn.changing() as registry:
        outdated = any(name not in registry for name in known)
        there = {}
        for item in listed:
            name, started = f"{node}:{item['tmux']}", float(item.get("started") or 0.0)
            there[name] = started
            current = registry.get(name)
            if current is None and outdated:
                continue
            if current is None or (current.started != started and known.get(name) == current.started):
                # An agent a member hired there, or one that took the name of an agent that ended.
                registry[name] = _pointer(name, item)
            elif current.started == started:
                current.address = str(item.get("address") or "") or current.address
                current.model = str(item.get("model") or "") or current.model
                current.relieved_by, current.relieves = str(item.get("relieved_by") or ""), str(item.get("relieves") or "")
        for name, started in known.items():
            if name not in there and name in registry and registry[name].started == started:
                del registry[name]


def survey(swarm_id: str, lines: int = 0, active: bool = False,
           timeout: float = ASK_SECONDS) -> tuple[list[spawn.Spawned], dict[str, Look | None]]:
    """Every member of the swarm on every machine, each with what it shows now.

    Of a member on another machine only `mark` and `prompt` are known unless `lines` asks for the
    foot of its screen: what a watcher needs every minute is whether it moved and whether it waits.

    A member whose machine did not answer has None: nothing is known of it. One whose machine left
    the relay is not running. Asking a machine also brings this one's pointer rows up to date: an
    agent a member hired there appears, one stopped there disappears. `active` tells each machine
    that the swarm still works, so it stays on while its members wait.
    """
    from . import swarm
    registry = spawn.load_registry()
    spawn.claim_addresses(registry, router.list_all)
    own, seen_there, cut, gone = own_node(), {}, set(), set()
    pending = {split(row.tmux)[0] for row in swarm.members_of(swarm_id, registry)} - {"", own}
    asked: set[str] = set()
    while pending and len(asked) < MAX_NODES:
        node = pending.pop()
        asked.add(node)
        known = pointers(node, swarm_id)
        try:
            answer = remote.call(node, "agents", timeout=timeout, swarm=swarm_id, lines=lines, active=active)
        except remote.Gone:
            gone.add(node)
            continue
        except (remote.Unreachable, remote.Refused):
            cut.add(node)
            continue
        rows = [item for item in answer.get("rows", []) if isinstance(item, dict) and item.get("tmux")]
        there = [item for item in rows if item.get("node") == node and ":" not in item["tmux"]]
        _reconcile(node, known, there)
        for item in there:
            seen_there[f"{node}:{item['tmux']}", float(item.get("started") or 0.0)] = Look(
                bool(item.get("running")), bool(item.get("attached")), str(item.get("screen") or ""),
                str(item.get("mark") or ""), bool(item.get("prompt")), str(item.get("trouble") or "")[:TROUBLE_CHARS],
                float(item["spent"]) if isinstance(item.get("spent"), (int, float)) else None, bool(item.get("model_only")))
        pending |= {str(item.get("node")) for item in rows if item.get("node") != node} - asked - {own, ""}
    members = sorted(swarm.members_of(swarm_id, spawn.load_registry()), key=lambda row: row.started)
    looks: dict[str, Look | None] = {}
    for row in members:
        node = split(row.tmux)[0]
        if not node:
            looks[row.tmux] = look(row.tmux, SCREEN_LINES, row.harness, row.address)
        elif node in gone:
            looks[row.tmux] = Look(False)
        else:
            # None for a machine that did not answer, and for a start its machine has not recorded yet.
            looks[row.tmux] = None if node in cut else seen_there.get((row.tmux, row.started))
    return members, looks


def press(row: spawn.Spawned, key: str = "Escape") -> bool:
    """Refuse what the agent's session asks, wherever it runs, with Escape or the key that stands in for it there.

    False when its machine did not take it.
    """
    node, name = split(row.tmux)
    if not node:
        spawn.press(name, spawn.refusal(spawn.screen(name, SCREEN_LINES)))
        return True
    try:
        remote.call(node, "agent-press", timeout=ASK_SECONDS, tmux=name, started=row.started, key=key)
    except (remote.Unreachable, remote.Refused):
        return False
    return True


def subscriptions(node: str = "", timeout: float = 90.0) -> list["subs.Sub"]:
    """What the harnesses of a machine have left; empty when it does not answer, or cannot tell."""
    from . import subs
    if not node or node == own_node():
        return subs.here()
    try:
        answer = remote.call(node, "subscriptions", timeout=timeout)
    except (remote.Unreachable, remote.Refused):
        return []
    return [subs.from_json(row) for row in answer.get("subscriptions") or [] if isinstance(row, dict) and row.get("harness")]


def relieve(old: spawn.Spawned, facts: "relief.Facts", backups: list["swarm.Member"], mode: str, until: float,
            model_only: bool) -> spawn.Spawned:
    """Have another agent take over from `old` on the machine it runs on; `remote.Refused` when nobody there can."""
    from . import relief
    node, name = split(old.tmux)
    if not node:
        try:
            return relief.relieve(old, facts, backups, mode, until, model_only)
        except relief.NoRelief as error:
            raise remote.Refused(f"nobody on this machine can take over: {error}") from None
    answer = remote.call(node, "agent-relieve", timeout=RELIEF_SECONDS, tmux=name, started=old.started, swarm=facts.swarm_id,
                         lead=facts.lead, initiator=facts.initiator, backups=[member.spec for member in backups], mode=mode,
                         until=until, model_only=model_only)
    row = _pointer(f"{node}:{answer['tmux']}", answer)
    with spawn.changing() as registry:
        registry[row.tmux] = row
        if old.tmux in registry:
            registry[old.tmux].relieved_by = row.address
    return row


def reinstate(old: spawn.Spawned) -> bool:
    """Give `old` its own messages again; False when its machine did not take it."""
    from . import relief
    node, name = split(old.tmux)
    if node:
        try:
            remote.call(node, "agent-relieve", timeout=ASK_SECONDS, tmux=name, started=old.started, reinstate=True)
        except (remote.Unreachable, remote.Refused):
            return False
    relief.reinstate(old)
    return True


def stop_address(address: str) -> bool:
    """End the agent at `NODE/harness:id` that this machine holds no row for; False when its machine stopped none."""
    node = address.partition("/")[0]
    return bool(remote.call(node, "agent-stop", timeout=ASK_SECONDS, address=address).get("stopped"))


def states(registry: dict[str, spawn.Spawned], timeout: float = 8.0) -> dict[str, bool | None]:
    """Whether each recorded agent runs, wherever it is; None for one whose machine did not answer."""
    nodes = sorted({split(name)[0] for name in registry} - {""})

    def ask(node: str) -> dict[tuple[str, float], bool] | None:
        try:
            rows = remote.call(node, "agents", timeout=timeout).get("rows", [])
        except remote.Gone:
            return {}
        except (remote.Unreachable, remote.Refused):
            return None
        return {(str(item.get("tmux")), float(item.get("started") or 0.0)): bool(item.get("running")) for item in rows
                if isinstance(item, dict)}
    with ThreadPoolExecutor(max_workers=max(1, len(nodes))) as pool:
        there = dict(zip(nodes, pool.map(ask, nodes)))
    result: dict[str, bool | None] = {}
    for name, row in registry.items():
        node, session = split(name)
        if not node:
            result[name] = spawn.tmux_taken(name)
        else:
            result[name] = None if there[node] is None else there[node].get((session, row.started), False)
    return result


# --- before the start: the machine, and the code on it --------------------------------------------


def session_name(harness: str, cwd: str) -> str:
    """A tmux session name for an agent on another machine, whose taken names this one cannot see."""
    return f"{spawn.tmux_name(harness, cwd, lambda name: False)[:56]}-{secrets.token_hex(2)}"


def commit_of(cwd: str) -> tuple[str, int]:
    """(commit, number of uncommitted files) of the repository `cwd` is in: the commit travels, the files do not.

    ValueError when `cwd` is in no git repository, or in one without a commit.
    """
    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", cwd, *args], check=False, capture_output=True, text=True)
    head = git("rev-parse", "--verify", "HEAD")
    if head.returncode:
        raise ValueError(f"{cwd} is not in a git repository with a commit: an agent on another machine works on a "
                         "commit sent to it")
    return head.stdout.strip(), len(git("status", "--porcelain").stdout.splitlines())


def plan(node: str, create: bool) -> str:
    """What `prepare` would do about `node` before any agent starts there, in one line."""
    from . import box, box_create, nodes
    item = box.load().get(node)
    if item is not None:
        return f"{node} is a box of this machine: powered on first if it is off"
    row = next((row for row in nodes.listed(box_create.relay()) if row["node"] == node), None)
    if row is not None:
        return (f"{node} is on the relay" if row.get("online")
                else f"{node} is on the relay but not answering: the machine that manages it would power it on first")
    if not create:
        raise box.BoxError(f"{node} is not on the relay: rent it with --create, or `one-conv live box create {node} --yes`")
    if box_create.logged_in():
        return f"would rent {node} first, a new VM, with this machine's Coder login: that takes minutes"
    try:
        return f"would rent {node} first, a new VM, through {remote.broker()}, which holds the Coder login: that takes minutes"
    except (remote.Refused, remote.Unreachable):
        raise box.BoxError("no VM can be rented: run `coder login` here, or `one-conv live serve --accept-boxes` on a "
                           "machine that has the Coder login") from None


def prepare(nodes: list[str], cwd: str, create: bool, harnesses: dict[str, str],
            say: Callable[[str], None]) -> dict[str, str | Exception]:
    """Make each machine ready, all at once, and give it `cwd`'s commit: the folder there, or what stopped it."""
    from . import box, box_create, hubclient

    def one(node: str) -> str | Exception:
        try:
            _given[node] = box_create.ready(node, create, say, cwd, harnesses.get(node, "")) or []
            return remote.send_checkout(node, cwd)
        except (box.BoxError, remote.Refused, remote.Unreachable, hubclient.HubUnavailable, hubclient.HubRefused,
                OSError, subprocess.TimeoutExpired) as error:
            return error
    with ThreadPoolExecutor(max_workers=max(1, len(nodes))) as pool:
        return dict(zip(nodes, pool.map(one, nodes)))
