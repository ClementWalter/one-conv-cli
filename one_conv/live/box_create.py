"""New boxes on demand: rent a Coder workspace, install what agents need, join it to the relay.

`live box create` goes from nothing to a node `live spawn --on NODE` can use. Every step can be run
again: a box whose setup stopped halfway is finished by creating it once more. The box runs the very
one-conv of the machine that creates it, uncommitted changes included. Logins stay a person's job,
unless the box gets them as `op://` references (`box.Box.env`).

A machine without a Coder login asks one that has it, over the relay (`remote.broker`); `handle_remote`
is that machine's side. A request names a box and nothing else: template, variables and folders are
the renting machine's own.
"""

import dataclasses
import fcntl
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path

from .. import update_check
from . import attach, box, box_setup, bridge, check, harnesses, hubclient, invite, nodes, service, snapshot, spawn

logger = logging.getLogger(__name__)

SETUP_TIMEOUT = 1200.0
JOIN_TIMEOUT = 300.0
# A bridge polls within seconds of its start; a VM boots in about a minute.
ONLINE_SECONDS = 180.0
# A poll this recent says the bridge runs now; the relay calls a node online for 60 s after its last one.
FRESH_SECONDS = 30.0
# The relay refuses to revoke a node until its last poll is this old.
LEASE_SECONDS = 60.0
CREATE_SECONDS = 1200.0
CHECK_SECONDS = 1200.0
# What `live box check` exits with; UNPROVEN is a box with no other one online to message.
READY, FAILED, UNPROVEN = 0, 1, 3
# A name both the relay (a node) and Coder (a workspace) accept.
NAME = re.compile(r"[a-z0-9](?:-?[a-z0-9]){0,31}")
COMMIT = re.compile(r"[0-9a-f]{40}")
# Per harness: the check that it is logged in, how a person logs it in, and the variables that replace a login.
LOGINS = {
    harness: (*harnesses.LOGINS[harness], variables) for harness, variables in spawn.LOGIN_VARIABLES.items()
}
Say = Callable[[str], None]


def _quiet(line: str) -> None:
    """Drops progress nobody reads."""


def check_name(name: str) -> None:
    if not NAME.fullmatch(name) or len(name) > 32:
        raise box.BoxError(f"{name!r} is not a box name: use lowercase letters, digits and single dashes, 32 at most")


def owned(name: str, run=subprocess.run) -> str:
    """`owner/name` of this login's workspace called `name`; empty when there is none."""
    return next((server for server in box.workspaces(run) if server.endswith(f"/{name}")), "")


def rent(name: str, defaults: box.Defaults, by: str = "", run=subprocess.run) -> box.Box:
    """Create Coder workspace `name` and register it; BoxError when one of that name exists already."""
    check_name(name)
    client = relay()
    if any(row["node"] == name for row in relay_nodes(client)):
        raise box.BoxError(f"{name} is already a node on the relay: pick another name")
    if server := owned(name, run):
        if box.workspaces(run).get(server) != box.RUNNING:
            raise box.BoxError(f"a Coder workspace named {name} exists already and does not run yet: another machine or "
                               "session may be creating it. Pick another name")
        raise box.BoxError(f"a Coder workspace named {name} exists already: pick another name, or register it with "
                           f"`one-conv live box add {name} --coder {server} --yes`")
    try:
        box.coder("create", name, "--template", defaults.template, "--use-parameter-defaults",
                  "--stop-after", box.STOP_AFTER, "--yes", run=run)
    finally:
        # A build that failed halfway leaves a workspace behind, which only a registered box can delete.
        if server := owned(name, run):
            item = box.Box(node=name, provider="coder", server=server, zone="", env=dict(defaults.env),
                           op_account=defaults.op_account, by=by)
            with box.editing() as boxes:
                boxes[name] = item
    if not server:
        raise box.BoxError(f"coder created {name} but does not list it")
    return item


def own_version() -> str:
    """The commit of the one-conv that runs here, uncommitted changes included; empty for a copy without git."""
    if not (update_check.ROOT / ".git").exists():
        return ""
    try:
        return check.from_working_tree(check.repo_at(str(update_check.ROOT))).commit
    except (check.CheckError, snapshot.SnapshotError) as error:
        raise box.BoxError(f"this machine's one-conv cannot be packed: {error}") from None


def send_one_conv(item: box.Box) -> bool:
    """Give the box this machine's one-conv; True when it had another version or none."""
    commit = own_version()
    if not commit:
        return False
    with tempfile.TemporaryFile() as bundle:
        made = subprocess.run(["git", "-C", str(update_check.ROOT), "bundle", "create", "-", check.REFS + commit[:12]],
                              check=False, stdout=bundle, stderr=subprocess.PIPE, text=True, timeout=300)
        if made.returncode:
            raise box.BoxError(f"git could not bundle one-conv: {made.stderr.strip()[-300:]}")
        bundle.seek(0)
        return "changed" in box.checked(item, "installing one-conv", "bash -c " + box.shlex.quote(box_setup.one_conv_script(commit)),
                                        timeout=SETUP_TIMEOUT, stdin=bundle)


def codex_version() -> str:
    """The Codex version here, for the box to have the same; empty without Codex."""
    if shutil.which("codex") is None:
        return ""
    found = subprocess.run(["codex", "--version"], check=False, capture_output=True, text=True, timeout=30).stdout.split()
    return found[-1] if found and re.fullmatch(r"\d+\.\d+\.\d+", found[-1]) else ""


def install(item: box.Box) -> str:
    """Install the base tools as the box's user, with this machine's one-conv; returns their versions."""
    packages = lambda: box.checked(item, "installing system packages", "sudo -n bash -s", timeout=SETUP_TIMEOUT,
                                   stdin=box_setup.packages_script() + box_setup.linger_script())

    def tools() -> None:
        send_one_conv(item)
        box.checked(item, "installing the agents", "bash -s", timeout=SETUP_TIMEOUT,
                    stdin=box_setup.tools_script(*box_setup.git_identity()))
    # The tools need git and curl; an image that has them installs everything at once.
    if box.run_on(item, "command -v git curl >/dev/null").returncode:
        packages()
    with ThreadPoolExecutor(max_workers=2) as pool:
        for step in [pool.submit(packages), pool.submit(tools)]:
            step.result()
    return box.checked(item, "installing Codex", "bash -s", timeout=SETUP_TIMEOUT, stdin=box_setup.codex_script(codex_version()))


def carry_acceptance(item: box.Box) -> None:
    """Let Claude Code run on the box in the modes the user accepted on this machine."""
    if accepted := [setting for flag, setting in spawn.CLAUDE_MODE_WARNINGS.items() if not spawn.unaccepted_mode("claude", [flag])]:
        box.checked(item, "allowing the accepted modes", "bash -s", stdin=box_setup.accept_script(accepted))


def joined(item: box.Box) -> bool:
    """Whether the box already holds a relay token as its node, its bridge running or not."""
    result = box.run_on(item, "one-conv live serve --status", timeout=60)
    return result.returncode == 0 and re.match(rf"(?:not )?running: node {re.escape(item.node)} ", result.stdout) is not None


def relay() -> hubclient.HubClient:
    try:
        client = hubclient.configured()
    except hubclient.HubRefused as error:
        raise box.BoxError(str(error)) from None
    if client is None:
        raise box.BoxError("this machine is not on a relay, so no box can join it: run `one-conv live join` first")
    return client


def join(item: box.Box) -> None:
    """Join the box to this machine's relay as its node, open to teleports."""
    saved = bridge.settings()
    if not (saved.get("hub") and saved.get("token")):
        raise box.BoxError("this machine is not on a relay, so no box can join it: run `one-conv live join` first")
    port = saved.get("hub_port") or invite.DEFAULT_HUB_PORT
    try:
        with invite.reach(saved["hub"], port) as url:
            made = invite.create(url, saved["token"], item.node, invite.parse_ttl(invite.DEFAULT_TTL), False)
    except (invite.InviteError, ValueError, RuntimeError) as error:
        raise box.BoxError(f"no invite for {item.node}: {error}") from None
    # Over stdin: a command line shows in the process list of both machines.
    box.checked(item, "joining the relay", timeout=JOIN_TIMEOUT,
                command=f"one-conv live join - --hub-port {int(port)} --accept-teleport --yes",
                stdin=invite.format_invite(saved["hub"], made["node"], made["code"]) + "\n")


def restart_bridge(item: box.Box) -> None:
    """Point the box's harnesses and its bridge service at the one-conv installed there now, and restart the bridge."""
    box.checked(item, "restarting the bridge", timeout=JOIN_TIMEOUT,
                command="one-conv live install --yes && one-conv live serve --install --yes")


class NotPolling(box.BoxError):
    """The relay answers this machine, but the box's bridge stays silent."""


def relay_nodes(client: hubclient.HubClient) -> list[dict]:
    try:
        return nodes.listed(client)
    except (hubclient.HubUnavailable, hubclient.HubRefused) as error:
        raise box.BoxError(f"the relay does not answer this machine: {error}") from None


def last_poll(node: str, client: hubclient.HubClient) -> float:
    """When the node last polled the relay, on the relay's clock; 0 when it never did."""
    return next((row.get("seen") or 0 for row in relay_nodes(client) if row["node"] == node), 0)


def wait_online(node: str, after: float, client: hubclient.HubClient, sleep: Callable[[float], None] = time.sleep,
                clock: Callable[[], float] = time.monotonic) -> None:
    """Wait for a poll newer than `after`: the relay keeps calling a stopped node online for a minute."""
    deadline = clock() + ONLINE_SECONDS
    while True:
        cut = None
        try:
            if last_poll(node, client) > after:
                return
        except box.BoxError as error:
            cut = error
        if clock() >= deadline:
            # A network cut here says nothing about the box.
            if cut is not None:
                raise cut
            raise NotPolling(f"{node}: its bridge did not poll the relay within {ONLINE_SECONDS:g}s. Read its log with "
                               f"`one-conv live box ssh {node} -- journalctl --user -u one-conv-bridge -n 50`")
        sleep(2.0)


def missing_logins(item: box.Box) -> dict[str, str]:
    """Harness -> the command that logs it in, for each installed harness that is not.

    Asked with the tmux server's variables, which the agents get and an ssh shell does not.
    """
    names = " ".join(item.env)
    # A variable absent from tmux prints an error on stderr and leaves nothing to evaluate.
    take = f'for name in {names}; do eval "$(tmux show-environment -g -s "$name" 2>/dev/null)"; done; ' if names else ""
    # Prints a line for a tool that is there without a login: a spare one that is not installed misses nothing.
    asked = "; ".join(f"! command -v {spawn.HARNESS_CLI[harness]} >/dev/null || {{ {status}; }} >/dev/null 2>&1 || echo {harness}"
                      for harness, (status, _, _) in LOGINS.items())
    missing = box.checked(item, "asking for its logins", take + asked, timeout=120).split()
    return {harness: login for harness, (_, login, _) in LOGINS.items() if harness in missing}


def free_name(node: str, client: hubclient.HubClient) -> None:
    """Revoke the token `node` still holds, if any; the relay refuses unless this machine gave it and nobody uses it.

    A workspace registered here proves nothing: another machine can have joined under its name.
    """
    try:
        nodes.revoke(client, node)
    except hubclient.HubRefused as error:
        if error.status != 404:
            raise box.BoxError(f"{node} cannot join again, its name is taken on the relay: {error}") from None
    except hubclient.HubUnavailable as error:
        raise box.BoxError(f"the relay does not answer this machine: {error}") from None


def with_references(item: box.Box, given: dict[str, str], defaults: box.Defaults, say: Say = _quiet) -> box.Box:
    """The box with the references `given` for it, and the defaults it lacks; one account holds all of them."""
    lacking = {name: reference for name, reference in defaults.env.items() if name not in item.env}
    kept = item.env.keys() - given.keys()
    if kept and item.op_account != defaults.op_account:
        if given:
            raise box.BoxError(f"{item.node} keeps {', '.join(sorted(kept))} from the 1Password account {item.op_account}: "
                               f"give them again with --env, or use --op-account {item.op_account}")
        if lacking:
            say(f"{item.node}: keeps its own references; the defaults are in another 1Password account")
        return item
    env = {**lacking, **item.env, **given}
    return dataclasses.replace(item, env=env, op_account=defaults.op_account) if env else item


def set_up(item: box.Box, replace: bool = False, say: Say = _quiet) -> dict[str, str]:
    """Everything between a running VM and a usable box; returns the logins still missing.

    With `replace`, for a box this machine registered, a node whose token no longer works gets a new one.
    """
    client = relay()
    box.wake(item)
    say(f"{item.node}: the VM runs; installing tools")
    say(f"{item.node}: {install(item)}")
    carry_acceptance(item)
    before = last_poll(item.node, client)
    if joined(item):
        restart_bridge(item)
        try:
            wait_online(item.node, before, client)
        except NotPolling:
            # A saved node name says nothing about its token, which the relay may have revoked.
            if not replace:
                raise
            say(f"{item.node}: its bridge runs but does not reach the relay; joining again")
            free_name(item.node, client)
            join(item)
            wait_online(item.node, before, client)
    else:
        if replace:
            free_name(item.node, client)
        join(item)
        wait_online(item.node, before, client)
    say(f"{item.node}: on the relay")
    box.push_env(item)
    return missing_logins(item)


@contextmanager
def sole_creator(name: str) -> Iterator[None]:
    """Refuse a second creation of `name` on this machine while the first one works."""
    path = box.registry_path().with_name(f"box-{name}.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise box.BoxError(f"{name} is being created by another command on this machine") from None
        yield


def create(name: str, defaults: box.Defaults | None = None, by: str = "", say: Say = _quiet,
           given: dict[str, str] | None = None) -> dict[str, str]:
    """Rent box `name`, or finish the one whose setup stopped halfway; returns the logins still missing.

    `given` holds the references asked for in this call; `defaults` includes them.
    """
    check_name(name)
    defaults = defaults or box.load_defaults()
    with sole_creator(name):
        item = box.load().get(name)
        if item is not None and item.provider != "coder":
            raise box.BoxError(f"{name} is a {item.provider} box, not one `box create` made")
        if item is not None and box.state(item) == "deleted":
            # A workspace deleted outside one-conv leaves its row here and its token on the relay.
            say(f"{name}: its VM is gone; forgetting it")
            remove(item)
            item = None
        if item is None:
            if defaults.env:
                say(f"{name}: reading {', '.join(defaults.env)} from 1Password")
            box.check_secrets(box.Box(name, "coder", name, "", env=defaults.env, op_account=defaults.op_account))
            say(f"{name}: renting a VM")
            return set_up(rent(name, defaults, by), say=say)
        wanted = with_references(item, given or {}, defaults, say)
        if wanted != item:
            # Read first: a wrong reference must not take the place of one that works.
            box.check_secrets(wanted)
        missing = set_up(wanted, replace=True, say=say)
        if wanted != item:
            # Stored once the box has the values: `ensure_env` compares names only, so it would take old ones for new.
            with box.editing() as boxes:
                boxes[name] = wanted
        return missing


def create_all(names: list[str], defaults: box.Defaults | None = None, say: Say = _quiet,
               broker: str = "", given: dict[str, str] | None = None) -> dict[str, dict | box.BoxError]:
    """Create several boxes at once, through `broker` when given; each name's missing logins, or what stopped it."""
    for name in names:
        check_name(name)

    def one(name: str) -> dict | box.BoxError:
        try:
            return create_through(broker, name, say) if broker else create(name, defaults, say=say, given=given)
        except (box.BoxError, hubclient.HubUnavailable, hubclient.HubRefused, OSError, subprocess.TimeoutExpired) as error:
            return error if isinstance(error, box.BoxError) else box.BoxError(f"{name}: {error}")

    with ThreadPoolExecutor(max_workers=max(1, len(names))) as pool:
        return dict(zip(names, pool.map(one, names)))


def _kill_tree(pid: int) -> None:
    """Kill a program and all it started: `uv run` leaves its child alive and holding the pipes."""
    procs = attach.list_procs()
    tree = [pid]
    for parent in tree:
        tree += [proc.pid for proc in procs.values() if proc.ppid == parent]
    for member in tree:
        with suppress(ProcessLookupError):
            os.kill(member, signal.SIGKILL)


def prove(node: str, cwd: str, peers: list[str] = (), harnesses: tuple[str, ...] = (), say: Say = _quiet) -> tuple[int, str]:
    """`live box check` on a box: its exit code and report, each line of its progress said as it comes.

    In a process of its own: a check registers a session under its process id.
    """
    options = [part for peer in peers for part in ("--peer", peer)]
    options += [part for harness in harnesses for part in ("--harness", harness)]
    argv = [str(service.LAUNCHER), "live", "box", "check", node, "--cwd", cwd, *options]
    progress = []
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as running:
        def follow() -> None:
            for line in running.stderr:
                progress.append(line.rstrip())
                say(f"{node}: {line.rstrip()}")
        limit = threading.Timer(CHECK_SECONDS, _kill_tree, [running.pid])
        follower = threading.Thread(target=follow, daemon=True)
        limit.start()
        follower.start()
        try:
            report = running.stdout.read()
            follower.join()
            code = running.wait()
        finally:
            limit.cancel()
    return code, report.strip() or "\n".join(progress[-20:]) or f"the check ended without a report (exit code {code})"


def finish(nodes: list[str], cwd: str, say: Say = _quiet, harnesses: tuple[str, ...] = ()) -> dict[str, tuple[int, str]]:
    """Send `cwd`'s commit to each new box, then prove that it works; each box's exit code and report."""
    from . import remote

    def one(node: str) -> tuple[int, str]:
        try:
            if _git(cwd, "rev-parse", "--verify", "HEAD"):
                say(f"{node}: the code is in {remote.send_checkout(node, cwd)}")
            say(f"{node}: checking everything an agent needs")
            return prove(node, cwd, [peer for peer in nodes if peer != node], harnesses, say)
        except (remote.Refused, remote.Unreachable, OSError) as error:
            return FAILED, str(error)

    with ThreadPoolExecutor(max_workers=max(1, len(nodes))) as pool:
        return dict(zip(nodes, pool.map(one, nodes)))


def power_on(item: box.Box, say: Say = _quiet, refresh: bool = False) -> None:
    """Power the box on if needed, wait for its bridge, and give it the variables it lacks, or all with `refresh`."""
    client = relay()
    before = last_poll(item.node, client)
    if box.settled(item) != box.RUNNING:
        say(f"{item.node}: powering on")
        box.start(item)
        # No ssh until the bridge polled: a login would start the services that must start alone.
        wait_online(item.node, before, client)
    elif time.time() - before > FRESH_SECONDS:
        wait_online(item.node, before, client)
    # The box cannot tell a renewed token from the old one: only whoever starts it on purpose knows.
    if refresh:
        box.push_env(item)
    else:
        box.ensure_env(item)


def remove(item: box.Box, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> None:
    """Delete the VM, forget the box, and revoke its token on the relay."""
    if item.provider != "coder" or box.state(item) != "deleted":
        box.delete(item)
    with box.editing() as boxes:
        boxes.pop(item.node, None)
    client, deadline = hubclient.configured(), clock() + LEASE_SECONDS + 15
    if client is None:
        return
    while True:
        try:
            nodes.revoke(client, item.node)
            return
        except (hubclient.HubRefused, hubclient.HubUnavailable) as error:
            # Already gone, or invited by a machine that alone may revoke it.
            if getattr(error, "status", None) in (403, 404):
                return
            if clock() >= deadline:
                raise box.BoxError(f"{item.node}'s VM is deleted, but the relay still knows it ({error}): run "
                                   f"`one-conv live nodes prune {item.node} --yes` later") from None
        sleep(5.0)


# --- From any machine on the relay ------------------------------------------------------------


def logged_in() -> bool:
    """Whether this machine can rent VMs itself."""
    if shutil.which("coder") is None:
        return False
    try:
        box.coder("whoami")
    except (box.BoxError, subprocess.TimeoutExpired):
        return False
    return True


def _remote(node: str = "") -> str:
    """The machine that holds the Coder login, or that manages `node`; empty when none answers."""
    from . import remote
    try:
        return remote.broker(node)
    except (remote.Refused, remote.Unreachable):
        return ""


def _ask(broker: str, kind: str, timeout: float = 60, **fields) -> dict:
    from . import remote
    try:
        return remote.call(broker, kind, timeout=timeout, **fields)
    except (remote.Refused, remote.Unreachable) as error:
        raise box.BoxError(f"{broker}: {error}") from None


def owned_here(broker: str = "") -> set[str]:
    """The Coder boxes this machine rented, itself or through `broker`."""
    if not broker:
        return {item.node for item in box.load().values() if item.provider == "coder"}
    try:
        return {row["node"] for row in _ask(broker, "box-list")["boxes"] if row["mine"]}
    except box.BoxError:
        return set()


def renter() -> str:
    """Who rents a box asked for here: empty for this machine, else a broker's node; BoxError when nobody can."""
    if logged_in():
        return ""
    if found := _remote():
        return found
    raise box.BoxError("no Coder login here, and no machine on the relay answers that it rents boxes: run `coder login`, "
                       "or `one-conv live serve --accept-boxes` on a machine that is logged in")


def can_create() -> bool:
    """Whether a box can be rented from here, by this machine or by one that accepts to do it."""
    return logged_in() or bool(_remote())


def create_through(broker: str, name: str, say: Say = _quiet, sleep: Callable[[float], None] = time.sleep,
                   clock: Callable[[], float] = time.monotonic) -> dict[str, str]:
    """Have `broker` create the box, then give it this machine's one-conv; returns the logins still missing."""
    commit = own_version()
    answer = _ask(broker, "box-create", name=name)
    deadline, step = clock() + CREATE_SECONDS, ""
    while answer["state"] == "creating":
        if clock() >= deadline:
            raise box.BoxError(f"{name}: not ready after {CREATE_SECONDS:g}s, last step: {step}")
        sleep(5.0)
        try:
            answer = _ask(broker, "box-status", name=name)
        except box.BoxError as error:
            # The broker keeps working through a network cut; only the deadline ends the wait.
            logger.debug("%s", error)
            continue
        if answer.get("step") and answer["step"] != step:
            step = answer["step"]
            say(step)
    if answer["state"] != "ready":
        raise box.BoxError(answer.get("error") or f"{name}: {broker} could not create it")
    if commit and answer.get("commit") != commit:
        say(f"{name}: installing this machine's one-conv")
        send_version(broker, name)
    return answer.get("missing_logins") or {}


def send_version(broker: str, name: str) -> None:
    """Replace the box's one-conv with the commit checked out here."""
    from . import remote
    root = str(update_check.ROOT)
    if _git(root, "status", "--porcelain"):
        raise box.BoxError(f"{name} runs {broker}'s one-conv and this machine's has uncommitted changes: commit them, "
                           "then run the command again")
    try:
        remote.send_checkout(name, root, name="one-conv-cli")
    except (remote.Refused, remote.Unreachable) as error:
        raise box.BoxError(f"{name}: {error}") from None
    _ask(broker, "box-upgrade", timeout=300, name=name, commit=_git(root, "rev-parse", "HEAD"))


def given(node: str, broker: str = "") -> list[str]:
    """The names of the variables `node` was given: by this machine, or as `broker`, which registered it, lists them."""
    item = box.load().get(node)
    if item is not None:
        return sorted(item.env)
    try:
        rows = _ask(broker, "box-list")["boxes"] if broker else []
    except box.BoxError:
        return []
    return next((list(row.get("env") or []) for row in rows if row["node"] == node), [])


def ready(node: str, create_it: bool = False, say: Say = _quiet, cwd: str = "", harness: str = "") -> list[str]:
    """Return once `node` answers on the relay with its variables in place; BoxError says why it cannot.

    A box that is off is powered on; an unknown one is rented only with `create_it`, gets the commit of
    `cwd`, and must pass its check for `harness`. The answer names the variables the box was given,
    as far as they are known here: an agent started there must find them.
    """
    item = box.load().get(node)
    if item is not None and not (create_it and item.provider == "coder" and box.state(item) == "deleted"):
        power_on(item, say)
        return given(node)
    client = relay()
    if item is None and any(row["node"] == node for row in relay_nodes(client)):
        if broker := _remote(node):
            return list(_ask(broker, "box-start", timeout=300, name=node).get("env") or [])
        if time.time() - last_poll(node, client) > FRESH_SECONDS:
            raise box.BoxError(f"{node} is not answering, and no machine online can power it on")
        return []
    if not create_it:
        raise box.BoxError(f"{node} is not on the relay: rent it with --create, or `one-conv live box create {node} --yes`")
    broker = ""
    if logged_in():
        create(node, say=say)
    elif broker := _remote():
        create_through(broker, node, say)
    else:
        raise box.BoxError("no VM can be rented: run `coder login` here, or `one-conv live serve --accept-boxes` on a "
                           "machine that has the Coder login")
    code, report = finish([node], cwd or str(Path.cwd()), say, (harness,) if harness else ())[node]
    if code not in (READY, UNPROVEN):
        raise box.BoxError(f"{node} is not ready:\n{report}\nRepair it with `one-conv live box check {node} --repair`, or "
                           f"delete it with `one-conv live box rm {node} --delete-vm --yes`")
    say(report)
    return given(node, broker)


# --- On the machine that holds the Coder login ------------------------------------------------

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def _job(name: str, by: str) -> None:
    def say(line: str) -> None:
        _jobs[name]["step"] = line
    try:
        missing = create(name, by=by, say=say)
        done = {"state": "ready", "missing_logins": missing, "commit": own_version()}
    except (box.BoxError, hubclient.HubUnavailable, hubclient.HubRefused, OSError, subprocess.TimeoutExpired) as error:
        logger.warning("box %s for %s: %s", name, by, error)
        done = {"state": "failed", "error": str(error)[:1500]}
    except Exception as error:
        # A job that never ends would leave its asker waiting; the details stay in this machine's log.
        logger.exception("box %s for %s", name, by)
        done = {"state": "failed", "error": f"{type(error).__name__}, see the bridge's log on the machine that rents"}
    _jobs[name] = {**_jobs[name], **done}


def _start_job(name: str, by: str) -> dict:
    with _jobs_lock:
        known = box.load().get(name)
        if known is not None and known.by != by:
            raise box.BoxError(f"{name} belongs to {known.by or 'this machine'}: pick another name")
        job = _jobs.get(name)
        if job is not None and job["by"] != by and job["state"] == "creating":
            raise box.BoxError(f"{name} is being created for another machine: pick another name")
        if job is None or job["state"] != "creating":
            _jobs[name] = {"state": "creating", "step": "", "by": by}
            threading.Thread(target=_job, args=(name, by), daemon=True).start()
        return dict(_jobs[name])


def upgrade(item: box.Box, commit: str) -> None:
    """Switch the box to the one-conv commit its asker sent there."""
    from . import remote
    client, sent = relay(), box.shlex.quote(remote.checkout_path(commit))
    before = last_poll(item.node, client)
    box.checked(item, "switching one-conv", f'cd "$HOME"/Documents/one-conv-cli && git fetch -q "$HOME"/{sent} HEAD '
                f"&& git checkout -q --detach {commit}", timeout=120)
    restart_bridge(item)
    wait_online(item.node, before, client)


def handle_remote(request: dict, sender: str) -> dict:
    """Answer a box request from node `sender`, whose identity the relay vouches for.

    Any node on the relay may wake a registered Coder box; everything else is for the node that asked
    for the box, and no request reaches a workspace that is not registered.
    """
    kind, by = request["kind"], sender.partition("/")[0]
    if kind == "box-list":
        # Every box commits as the machine that rents it, which its check expects.
        return {"identity": "{} <{}>".format(*box_setup.git_identity()),
                "boxes": [{"node": item.node, "state": box.state(item), "env": sorted(item.env), "mine": item.by == by}
                          for item in box.load().values() if item.provider == "coder"]}
    name = str(request.get("name") or "")
    check_name(name)
    if kind == "box-create":
        return _start_job(name, by)
    item = box.load().get(name)
    if kind == "box-status":
        job = _jobs.get(name)
        if job is not None and job["by"] == by:
            return dict(job)
        if item is None or item.by != by:
            raise box.BoxError(f"no box {name} was created for {by}")
        return {"state": "failed", "error": f"{name}: its creation was interrupted; ask for it again to finish it"}
    if kind == "box-start" and item is not None and item.provider == "coder":
        # An agent on one box may need a teammate's box awake, whoever rented it.
        power_on(item, refresh=request.get("refresh") is True)
        # Names only: whoever starts an agent there makes the start depend on them.
        return {"node": name, "env": sorted(item.env)}
    if item is None or item.by != by:
        raise box.BoxError(f"no box {name} was created for {by}")
    if kind == "box-stop":
        box.stop(item)
    elif kind == "box-delete":
        remove(item)
        _jobs.pop(name, None)
    elif kind == "box-repair":
        return {"missing_logins": set_up(item, replace=True)}
    elif kind == "box-upgrade":
        commit = str(request.get("commit") or "")
        if not COMMIT.fullmatch(commit):
            raise box.BoxError("a commit is 40 hexadecimal digits")
        upgrade(item, commit)
    else:
        raise box.BoxError(f"unknown request {kind}")
    return {"node": name}


def _git(cwd: str, *args: str) -> str:
    result = subprocess.run(["git", "-C", cwd, *args], check=False, capture_output=True, text=True, timeout=60)
    return result.stdout.strip() if result.returncode == 0 else ""


def remote_folder(cwd: str) -> str:
    """Where `cwd`'s repository lives on every box, relative to its home; empty outside a git repository."""
    common = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return ""
    # Every worktree of one repository shares one clone on the box.
    root = Path(common).parent if Path(common).name == ".git" else Path(common)
    return f"Documents/{root.name.removesuffix('.git')}"
