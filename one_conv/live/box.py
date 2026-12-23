"""Cloud boxes: relay nodes on a cloud VM that this machine powers on for a teleport and off when idle.

A box is a node joined like any other (`live invite` / `live join --accept-teleport`) whose VM this
machine can start and stop through the provider's CLI (Scaleway's `scw` or `coder`, logged in here).
Its disk is kept while it is off, so tools, logins and checkouts installed on it stay for the next
teleport; only compute stops being billed. The registry lives in boxes.json and boxes-more.json next to the bridge
settings, so only machines that registered a box manage it.

`live teleport` to a box that is off powers it on first. The bridge of a machine that registered
boxes powers a box off once no session on it was busy for IDLE_MINUTES, from the relay's published
sessions, and nobody is logged in to it over ssh; it never touches a box it has not seen running for
that long.

`run_on` runs a command on a box over ssh. A Coder workspace has no public address: ssh reaches it
through `coder ssh --stdio`, which would power a stopped workspace on, so that is turned off.

`env` names variables every agent on the box gets, each as an `op://` reference. The values are read
with 1Password's `op` here and go over ssh stdin into the box's tmux server: no file ever holds them.
That server forgets them when the VM restarts, so `ensure_env` pushes them again before an agent starts.

A Coder workspace also stops by itself at a deadline. It is rented for STOP_AFTER, and the keeper
moves that deadline while a session works, so a sleeping laptop never cuts an agent short.
"""

import fcntl
import getpass
import json
import logging
import os
import re
import shlex
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from . import bridge, codex_env

logger = logging.getLogger(__name__)

PROVIDERS = ("scaleway", "coder")
# The fields every released version reads from boxes.json.
BOXES_FIELDS = ("node", "provider", "server", "zone", "user")
IDLE_MINUTES = 30.0
# How often the bridge looks at its boxes' sessions.
CHECK_SECONDS = 60.0
# Without a look at the sessions for this long (this machine slept, or lost the relay), nobody knows who worked.
BLIND_SECONDS = 300.0
SCW_TIMEOUT = 300.0
CODER_TIMEOUT = 900.0
# How long a Coder workspace runs before it stops by itself, and how often a working one gets that long again.
STOP_AFTER = "24h"
EXTEND_SECONDS = 3600.0
OP_TIMEOUT = 60.0
# Workspace states that end by themselves; Coder refuses any order until they do.
CHANGING = ("pending", "starting", "stopping", "canceling", "deleting")
SETTLE_SECONDS = 600.0
# The account every Coder workspace logs in as, unless the box names another.
CODER_USER = "coder"
SSH_TIMEOUT = 30.0
# A powered-on VM boots its ssh server well within this.
SSH_WAIT_SECONDS = 180.0
RUNNING = "running"
STOPPED = "stopped"
# What ssh itself exits with when it cannot reach the host; a remote command's own code is passed through.
SSH_FAILED = 255
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class BoxError(Exception):
    """A box that cannot be found, started or stopped."""


@dataclass
class Box:
    node: str
    provider: str
    server: str
    zone: str
    # The box account to ssh in as; empty means this machine's user name, as box-bootstrap.py creates it.
    user: str = ""
    # Variable name -> `op://` reference, for the agents that run there.
    env: dict[str, str] = field(default_factory=dict)
    # The 1Password account that holds the references; empty means op's own default.
    op_account: str = ""
    # The relay node that asked for the box; empty when this machine did.
    by: str = ""

    @property
    def login(self) -> str:
        return self.user or (CODER_USER if self.provider == "coder" else getpass.getuser())


def registry_path() -> Path:
    return bridge.bridge_dir().parent / "boxes.json"


def more_path() -> Path:
    """What boxes.json has no field for; a bridge that predates it exits on a field it does not know."""
    return registry_path().with_name("boxes-more.json")


def _rows(path: Path) -> dict[str, dict]:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def load() -> dict[str, Box]:
    rows, more = _rows(registry_path()), _rows(more_path())
    known = {item.name for item in fields(Box)}
    merged = {node: {**rows.get(node, {}), **more.get(node, {})} for node in {**rows, **more}}
    # A box unregistered by an older version leaves only its extra fields behind.
    return {node: Box(**{key: value for key, value in entry.items() if key in known})
            for node, entry in merged.items() if "provider" in entry}


def _write(path: Path, rows: dict[str, dict]) -> None:
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps(rows, indent=2) + "\n")
    partial.replace(path)


def save(boxes: dict[str, Box]) -> None:
    """Scaleway boxes stay in boxes.json with its five fields; Coder ones and every other field go to boxes-more.json."""
    registry_path().parent.mkdir(parents=True, exist_ok=True)
    rows, more = {}, {}
    for node, box in sorted(boxes.items()):
        entry = asdict(box)
        if box.provider == "scaleway":
            rows[node] = {key: entry.pop(key) for key in BOXES_FIELDS}
            entry = {key: value for key, value in entry.items() if value}
        if entry:
            more[node] = entry
    _write(more_path(), more)
    _write(registry_path(), rows)


@contextmanager
def editing() -> Iterator[dict[str, Box]]:
    """The registry, saved on exit; one editor at a time, since several boxes are created at once."""
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        boxes = load()
        yield boxes
        save(boxes)


@dataclass
class Defaults:
    """What every box created from this machine starts with."""

    env: dict[str, str] = field(default_factory=dict)
    op_account: str = ""
    template: str = "default"


def defaults_path() -> Path:
    return registry_path().with_name("box-defaults.json")


def load_defaults() -> Defaults:
    try:
        return Defaults(**json.loads(defaults_path().read_text()))
    except FileNotFoundError:
        return Defaults()
    except (ValueError, TypeError) as error:
        raise BoxError(f"{defaults_path()} cannot be read: {error}") from None


def save_defaults(defaults: Defaults) -> None:
    defaults_path().parent.mkdir(parents=True, exist_ok=True)
    defaults_path().write_text(json.dumps(asdict(defaults), indent=2) + "\n")


def idle_minutes() -> float:
    """ONE_CONV_BOX_IDLE_MINUTES, else IDLE_MINUTES; 0 never powers a box off."""
    try:
        return float(os.environ.get("ONE_CONV_BOX_IDLE_MINUTES", IDLE_MINUTES))
    except ValueError:
        return IDLE_MINUTES


def _scw(*args: str, run=subprocess.run) -> dict:
    if shutil.which("scw") is None and run is subprocess.run:
        raise BoxError("the Scaleway CLI `scw` is not installed here (brew install scw, then scw init)")
    result = run(["scw", *args, "-o", "json"], check=False, capture_output=True, text=True, timeout=SCW_TIMEOUT)
    if result.returncode:
        raise BoxError(f"scw {' '.join(args[:3])} failed: {(result.stderr or result.stdout).strip()[:300]}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def coder(*args: str, run=subprocess.run) -> str:
    """The output of the `coder` CLI; BoxError when it is missing or fails."""
    if shutil.which("coder") is None and run is subprocess.run:
        raise BoxError("the Coder CLI `coder` is not installed here (then: coder login <url>)")
    result = run(["coder", *args], check=False, capture_output=True, text=True, timeout=CODER_TIMEOUT,
                 stdin=subprocess.DEVNULL)
    if result.returncode:
        # The build's debug lines come first; the reason follows the last `error:`.
        reason = (result.stderr or result.stdout).strip().rpartition("error:")[2].strip()
        raise BoxError(f"coder {' '.join(args[:2])} failed: {reason[-600:]}")
    return result.stdout


def workspaces(run=subprocess.run) -> dict[str, str]:
    """`owner/name` -> state of the Coder workspaces this login owns."""
    # Agent logs in the listing carry raw control characters.
    rows = json.loads(coder("list", "-o", "json", run=run) or "[]", strict=False)
    return {f"{row['owner_name']}/{row['name']}": row["latest_build"]["status"] for row in rows or []}


def state(box: Box, run=subprocess.run) -> str:
    """The VM's provider state: running, stopped, starting, stopping, ..."""
    if box.provider == "coder":
        return workspaces(run).get(box.server, "deleted")
    return _scw("instance", "server", "get", box.server, f"zone={box.zone}", run=run).get("state", "")


def settled(box: Box, run=subprocess.run, sleep: Callable[[float], None] = time.sleep,
            clock: Callable[[], float] = time.monotonic) -> str:
    """The VM's state once no start, stop or deletion is under way."""
    deadline = clock() + SETTLE_SECONDS
    while (current := state(box, run)) in CHANGING and box.provider == "coder":
        if clock() >= deadline:
            raise BoxError(f"{box.node} is still {current} after {SETTLE_SECONDS:g}s")
        sleep(3.0)
    return current


def start(box: Box, run=subprocess.run) -> bool:
    """Power the VM on and wait until it runs; False when it already ran."""
    if settled(box, run) == RUNNING:
        return False
    if box.provider == "coder":
        coder("start", box.server, "--yes", run=run)
        return True
    _scw("instance", "server", "start", box.server, f"zone={box.zone}", "-w", run=run)
    return True


def address(box: Box, run=subprocess.run) -> str:
    """The host ssh logs in to: the VM's first public IP, empty when it has none, or a Coder workspace's name."""
    if box.provider == "coder":
        return box.server.replace("/", "--")
    server = _scw("instance", "server", "get", box.server, f"zone={box.zone}", run=run)
    ips = [ip.get("address") for ip in server.get("public_ips") or [] if ip.get("address")]
    return ips[0] if ips else ""


TERMINAL_PS = ["ps", "-eo", "pid=,ppid=,tty=,comm="]


def coder_terminals(output: str, tmux_servers: set[int] | None = None) -> list[str]:
    """Coder opens terminals without recording them in utmp. Count each outer terminal once."""
    processes = {}
    try:
        for line in output.splitlines():
            pid, parent, tty, command = line.split(None, 3)
            processes[int(pid)] = (int(parent), tty, command)
    except ValueError:
        raise BoxError("cannot read the terminal process list") from None
    if not processes:
        raise BoxError("empty terminal process list")

    def in_pane(pid: int) -> bool:
        # The keeper ignores all panes. Reboot checks only the default server separately.
        seen = set()
        while pid in processes and pid not in seen:
            seen.add(pid)
            parent, _, command = processes[pid]
            if command == "tmux: server" and (tmux_servers is None or pid in tmux_servers):
                return True
            pid = parent
        return False

    # A background job can keep its pane's tty after its parent exits.
    terminals = {pid: tty for pid, (_, tty, _) in processes.items() if tty.startswith("pts/")}
    panes = {tty for pid, tty in terminals.items() if in_pane(pid)}
    return sorted(set(terminals.values()) - panes)


def ssh_logins(box: Box, run=subprocess.run) -> list[str]:
    """Terminal logins on the box; empty when there are none or a Scaleway box cannot be reached.

    A Coder workspace that cannot be reached is a BoxError: whoever works there would lose their session.
    A command run over ssh, such as this check itself, opens no terminal, so it is not listed."""
    host = address(box, run)
    if not host:
        return []
    command = shlex.join(TERMINAL_PS) if box.provider == "coder" else "who"
    try:
        result = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *_proxy(box), f"{box.login}@{host}", command],
                     check=False, capture_output=True, text=True, timeout=SSH_TIMEOUT)
    except subprocess.TimeoutExpired:
        result = subprocess.CompletedProcess([], SSH_FAILED, "", "")
    if result.returncode and box.provider == "coder":
        raise BoxError(f"{box.node} does not say who is logged in")
    if box.provider == "coder":
        return coder_terminals(result.stdout)
    return [line for line in result.stdout.splitlines() if line.strip()] if result.returncode == 0 else []


def _proxy(box: Box) -> list[str]:
    """ssh options that reach a box without a public address; none for the others."""
    if box.provider != "coder":
        return []
    # `coder` authenticates both ends itself, and a workspace's host key changes with every rebuild.
    return ["-o", f"ProxyCommand=coder ssh --disable-autostart --stdio {box.server}", "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR"]


def run_on(box: Box, command: list[str] | str, stdin=None, timeout: float = SSH_TIMEOUT,
           run=subprocess.run) -> subprocess.CompletedProcess:
    """Run words, or one shell line, on the box; `stdin` is text or an open file. Exit code 255 means unreachable."""
    host = address(box, run)
    if not host:
        raise BoxError(f"{box.node} has no public IP")
    line = command if isinstance(command, str) else shlex.join(command)
    source = {"input": stdin} if isinstance(stdin, str) else {"stdin": stdin or subprocess.DEVNULL}
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", *_proxy(box), f"{box.login}@{host}", line]
    try:
        return run(argv, check=False, capture_output=True, text=True, timeout=timeout, **source)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, SSH_FAILED, "", f"no answer within {timeout:g}s")


def checked(box: Box, what: str, command: list[str] | str, **options) -> str:
    """The output of a command that must succeed on the box; BoxError says what failed."""
    result = run_on(box, command, **options)
    if result.returncode:
        raise BoxError(f"{box.node}: {what} failed: {(result.stderr or result.stdout).strip()[-2000:]}")
    return result.stdout.strip()


def wake(box: Box, run=subprocess.run, sleep: Callable[[float], None] = time.sleep,
         clock: Callable[[], float] = time.monotonic) -> bool:
    """Power the box on if needed and wait until it takes commands; False when it already ran."""
    started = start(box, run)
    deadline = clock() + SSH_WAIT_SECONDS
    while run_on(box, "true", run=run).returncode:
        if clock() >= deadline:
            raise BoxError(f"{box.node} runs but takes no ssh command after {SSH_WAIT_SECONDS:g}s")
        sleep(3.0)
    return started


def parse_env(pairs: tuple[str, ...]) -> dict[str, str]:
    """`NAME=op://vault/item/field` pairs; a plain value is refused so no secret lands in the registry."""
    env = {}
    for pair in pairs:
        name, _, reference = pair.partition("=")
        if not ENV_NAME.fullmatch(name) or not reference.startswith("op://"):
            # The pair may be a bare secret, so none of it is repeated.
            raise BoxError("--env takes NAME=op://vault/item/field, not a value")
        env[name] = reference
    return env


# What op's message says -> what to do about it. The message itself can quote what op read, so it is never shown.
OP_REASONS = (
    ("found no accounts for filter", "this machine's `op` does not know the account {account}: add it with `op account add`"),
    ("isn't an item", "{reference} names an item that is not there: create it, or correct the reference"),
    ("isn't a vault", "{reference} names a vault that this account does not have: correct the reference"),
    ("isn't a field", "{reference} names a field that the item does not have: add it, or correct the reference"),
    ("does not have a field", "{reference} names a field that the item does not have: add it, or correct the reference"),
    ("not currently signed in", "1Password is locked for {account}: unlock it, then run the command again"),
    ("session expired", "1Password is locked for {account}: unlock it, then run the command again"),
    ("authorization", "1Password's approval was refused or timed out for {account}: run the command again and approve it"),
    ("connecting to desktop app", "the 1Password app does not answer: open and unlock it, then run the command again"),
)
OP_UNKNOWN = "1Password refused {reference} in {account}: check that the item is there and that the account can read it"


def check_account(env: dict[str, str], op_account: str) -> None:
    """Refuse references without their account: `op` would ask whichever account it used last."""
    if env and not op_account:
        raise BoxError("say which 1Password account holds the references: --op-account ACCOUNT")


def check_secrets(box: Box, run=subprocess.run) -> None:
    """Read every reference once and keep nothing, so a bad one is known before a VM is rented."""
    for name in box.env:
        _secret(box, name, run)


def _secret(box: Box, name: str, run) -> str:
    """The value behind variable `name`; no error text ever holds it."""
    check_account(box.env, box.op_account)
    try:
        found = run(["op", "read", "--no-newline", "--account", box.op_account, box.env[name]], check=False, capture_output=True, text=True,
                    timeout=OP_TIMEOUT, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise BoxError("the 1Password CLI `op` is not installed on this machine") from None
    except subprocess.TimeoutExpired:
        raise BoxError(f"{name} for {box.node}: 1Password did not answer for {box.op_account}: unlock it, then run the "
                       "command again") from None
    if found.returncode:
        reason = next((text for sign, text in OP_REASONS if sign in found.stderr), OP_UNKNOWN)
        raise BoxError(f"{name} for {box.node}: " + reason.format(account=box.op_account, reference=box.env[name]))
    if not found.stdout or "\n" in found.stdout:
        raise BoxError(f"{name} for {box.node} must be one line of text in 1Password")
    return found.stdout


def keep_out_of_codex_files(box: Box, run=subprocess.run) -> None:
    """Have the box's Codex leave the variables of `env` out of the shell snapshots it writes to disk."""
    done = run_on(box, ["bash", "-lc", 'PATH="$HOME/.local/bin:$PATH" exec uv run -q --no-project --python ">=3.11" python - "$@"',
                        "bash", *box.env], stdin=Path(codex_env.__file__).read_text(), timeout=120, run=run)
    if done.returncode:
        raise BoxError(f"{box.node}: Codex would write {', '.join(box.env)} to its disk, so they were not sent: "
                       f"{done.stderr.strip()[-300:]}")


def push_env(box: Box, run=subprocess.run) -> None:
    """Give the box's tmux server the values behind `env`; they last until the VM or that server restarts."""
    if not box.env:
        return
    lines = ["set-option -g exit-empty off"]
    for name in box.env:
        quoted = re.sub(r'(["\\$])', r"\\\1", _secret(box, name, run))
        lines.append(f'set-environment -g {name} "{quoted}"')
    # Before any agent can start with them.
    keep_out_of_codex_files(box, run)
    # tmux may echo a bad line back, so its message is not shown.
    if run_on(box, "tmux start-server \\; source-file -", stdin="\n".join(lines) + "\n", run=run).returncode:
        raise BoxError(f"{box.node}: tmux did not take the variables {', '.join(box.env)}")


def missing_env(box: Box, run=subprocess.run) -> list[str]:
    """The names in `env` that the box's tmux server does not have; no value leaves the box."""
    if not box.env:
        return []
    names = run_on(box, "tmux show-environment -g 2>/dev/null | cut -d= -f1", run=run)
    if names.returncode == SSH_FAILED:
        raise BoxError(f"{box.node} cannot be reached over ssh, so its variables are unknown")
    return [name for name in box.env if name not in names.stdout.split()]


def ensure_env(box: Box, run=subprocess.run) -> bool:
    """Push `env` when the box lost any of it; True when it did."""
    if not missing_env(box, run):
        return False
    push_env(box, run)
    return True


def extend(box: Box, run=subprocess.run) -> None:
    """Let a running Coder workspace run for STOP_AFTER from now; the other providers set no deadline."""
    if box.provider == "coder":
        coder("schedule", "extend", box.server, STOP_AFTER, run=run)


def wait_ssh(host: str, timeout: float = SSH_WAIT_SECONDS, connect=socket.create_connection,
             clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> bool:
    """True once `host` accepts TCP connections on port 22, False after `timeout` seconds."""
    deadline = clock() + timeout
    while True:
        try:
            connect((host, 22), timeout=5).close()
            return True
        except OSError:
            if clock() >= deadline:
                return False
            sleep(3.0)


def ssh_command(box: Box, host: str, remote: tuple[str, ...] = ()) -> list[str]:
    """`ssh -t USER@HOST [command]`; like ssh, the remote shell runs the words joined by spaces."""
    argv = ["ssh", "-t", *_proxy(box), f"{box.login}@{host}"]
    return [*argv, " ".join(remote)] if remote else argv


def stop(box: Box, run=subprocess.run) -> bool:
    """Power the VM off and keep its disk; False when it was not running."""
    if settled(box, run) != RUNNING:
        return False
    if box.provider == "coder":
        coder("stop", box.server, "--yes", run=run)
        return True
    _scw("instance", "server", "stop", box.server, f"zone={box.zone}", "-w", run=run)
    return True


def delete(box: Box, run=subprocess.run) -> None:
    """Delete the VM with its IPs and volumes; a running VM is powered off first, as Scaleway requires."""
    if box.provider == "coder":
        settled(box, run)
        coder("delete", box.server, "--yes", run=run)
        return
    stop(box, run)
    # A flexible IP or volume left behind keeps being billed with no server.
    _scw("instance", "server", "delete", box.server, f"zone={box.zone}", "with-ip=true", "with-volumes=all", run=run)


def idle_boxes(boxes: dict[str, Box], sessions: list[dict], last_busy: dict[str, float], now: float,
               idle_seconds: float) -> list[str]:
    """Nodes whose sessions were not busy for idle_seconds; updates `last_busy` from `sessions`.

    A node first seen here starts its clock now, so a box is never stopped on the first look.
    """
    for row in sessions:
        if row.get("node") in boxes and row.get("status") == "busy" and row.get("online", True):
            last_busy[row["node"]] = now
    idle = []
    for node in boxes:
        last_busy.setdefault(node, now)
        if idle_seconds > 0 and now - last_busy[node] >= idle_seconds:
            idle.append(node)
    return idle


def agents_active(box: Box, idle_seconds: float) -> bool:
    """Whether a swarm needed the box's agents within `idle_seconds`: one that waits for a teammate looks idle.

    BoxError when a Coder box does not answer: its agents may be at work behind a network cut, and the
    workspace stops by itself at its deadline.
    """
    from . import remote
    try:
        ago = remote.call(box.node, "agents", timeout=20).get("active_ago")
    except (remote.Unreachable, remote.Refused) as error:
        if box.provider == "coder":
            raise BoxError(f"{box.node} does not say whether its agents work: {error}") from None
        # A Scaleway box has no deadline of its own, and may run a version without this question.
        return False
    return ago is not None and ago < idle_seconds


class Keeper:
    """Powers off this machine's boxes once idle and keeps working ones past their provider's deadline.

    Run from the bridge loop; one thread at a time does the provider calls."""

    def __init__(self, idle_seconds: float | None = None, check_seconds: float = CHECK_SECONDS,
                 clock: Callable[[], float] = time.time, stopper: Callable[[Box], bool] = stop,
                 logins: Callable[[Box], list[str]] = ssh_logins, extender: Callable[[Box], None] = extend,
                 active: Callable[[Box, float], bool] = agents_active):
        self.idle_seconds = idle_minutes() * 60 if idle_seconds is None else idle_seconds
        self.check_seconds, self.clock, self.stopper, self.logins = check_seconds, clock, stopper, logins
        self.extender, self.active = extender, active
        self.last_busy: dict[str, float] = {}
        self.extended: dict[str, float] = {}
        self.checked = None
        self.looked: float | None = None
        self.worker: threading.Thread | None = None

    def poll(self, client) -> list[str]:
        """Check at most every check_seconds; returns the nodes that looked idle, whose stop it started."""
        boxes = load()
        if not boxes:
            return []
        now = self.clock()
        if self.checked is not None and now - self.checked < self.check_seconds:
            return []
        if self.worker is not None and self.worker.is_alive():
            return []
        self.checked = now
        sessions = client.request("GET", "/v1/sessions").get("sessions", [])
        if self.looked is not None and now - self.looked > BLIND_SECONDS:
            self.last_busy.clear()
        self.looked = now
        idle = idle_boxes(boxes, sessions, self.last_busy, now, self.idle_seconds)
        due = [node for node in boxes if self.last_busy[node] == now and node not in idle
               and now - self.extended.setdefault(node, now) >= EXTEND_SECONDS]
        if idle or due:
            self.worker = threading.Thread(target=self._work, args=([boxes[node] for node in idle],
                                                                    [boxes[node] for node in due]), daemon=True)
            self.worker.start()
        return idle

    def _work(self, idle: list[Box], due: list[Box]) -> None:
        for box in idle:
            try:
                if self.active(box, self.idle_seconds):
                    logger.info("kept box %s on: its agents are part of a working team", box.node)
                    self._extend(box)
                elif logged_in := self.logins(box):
                    logger.info("kept box %s on: %d ssh login(s)", box.node, len(logged_in))
                    self._extend(box)
                elif self.stopper(box):
                    logger.info("powered off box %s: no busy session for %.0f min", box.node, self.idle_seconds / 60)
            except (BoxError, subprocess.TimeoutExpired, OSError) as error:
                logger.warning("could not power off box %s: %s", box.node, error)
            # Restart the clock either way: a failed stop is retried after another idle period.
            self.last_busy[box.node] = self.clock()
        for box in due:
            self._extend(box)

    def _extend(self, box: Box) -> None:
        self.extended[box.node] = self.clock()
        try:
            self.extender(box)
        except (BoxError, subprocess.TimeoutExpired, OSError) as error:
            logger.warning("could not move the stop time of box %s: %s", box.node, error)
