"""Cloud boxes: relay nodes on a cloud VM that this machine powers on for a teleport and off when idle.

A box is a node joined like any other (`live invite` / `live join --accept-teleport`) whose VM this
machine can start and stop through the provider's CLI (Scaleway's `scw` or `coder`, logged in here).
Its disk is kept while it is off, so tools, logins and checkouts installed on it stay for the next
teleport; only compute stops being billed. The registry lives in boxes.json next to the bridge
settings, so only machines that registered a box manage it.

`live teleport` to a box that is off powers it on first. The bridge of a machine that registered
boxes powers a box off once no session on it was busy for IDLE_MINUTES, from the relay's published
sessions, and nobody is logged in to it over ssh; it never touches a box it has not seen running for
that long.

`run_on` runs a command on a box over ssh. A Coder workspace has no public address: ssh reaches it
through `coder ssh --stdio`, which would power a stopped workspace on, so that is turned off.

`env` names variables every agent on the box gets, each as an `op://` reference. The values are read
with 1Password's `op` here and go over ssh stdin into the box's tmux server: no file ever holds them.
"""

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
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import bridge

logger = logging.getLogger(__name__)

PROVIDERS = ("scaleway", "coder")
IDLE_MINUTES = 30.0
# How often the bridge looks at its boxes' sessions.
CHECK_SECONDS = 60.0
SCW_TIMEOUT = 300.0
CODER_TIMEOUT = 900.0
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

    @property
    def login(self) -> str:
        return self.user or (CODER_USER if self.provider == "coder" else getpass.getuser())


def registry_path() -> Path:
    return bridge.bridge_dir().parent / "boxes.json"


def load() -> dict[str, Box]:
    try:
        data = json.loads(registry_path().read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return {node: Box(**entry) for node, entry in data.items()}


def save(boxes: dict[str, Box]) -> None:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({node: asdict(box) for node, box in sorted(boxes.items())}, indent=2) + "\n")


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
        raise BoxError(f"coder {' '.join(args[:2])} failed: {(result.stderr or result.stdout).strip()[-600:]}")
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


def start(box: Box, run=subprocess.run) -> bool:
    """Power the VM on and wait until it runs; False when it already ran."""
    if state(box, run) == RUNNING:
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


def ssh_logins(box: Box, run=subprocess.run) -> list[str]:
    """Terminal logins on the box (`who`); empty when there are none or the box cannot be reached.

    A command run over ssh, such as this check itself, opens no terminal, so it is not listed."""
    host = address(box, run)
    if not host:
        return []
    try:
        result = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *_proxy(box), f"{box.login}@{host}", "who"],
                     check=False, capture_output=True, text=True, timeout=SSH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return []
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
            raise BoxError(f"--env takes NAME=op://vault/item/field, not a value ({name or 'no name'})")
        env[name] = reference
    return env


def push_env(box: Box, run=subprocess.run) -> None:
    """Give the box's tmux server the values behind `env`; they last until the VM or that server restarts."""
    if not box.env:
        return
    lines = ["set-option -g exit-empty off"]
    for name, reference in box.env.items():
        found = run(["op", "read", "--no-newline", reference], check=False, capture_output=True, text=True, timeout=60)
        if found.returncode:
            raise BoxError(f"op could not read {name} for {box.node}: {found.stderr.strip()[-300:]}")
        if "\n" in found.stdout:
            raise BoxError(f"{name} for {box.node} spans several lines, which tmux cannot take")
        quoted = re.sub(r'(["\\$])', r"\\\1", found.stdout)
        lines.append(f'set-environment -g {name} "{quoted}"')
    # tmux may echo a bad line back, so its message is not shown.
    if run_on(box, "tmux start-server \\; source-file -", stdin="\n".join(lines) + "\n", run=run).returncode:
        raise BoxError(f"{box.node}: tmux did not take the variables {', '.join(box.env)}")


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
    if state(box, run) != RUNNING:
        return False
    if box.provider == "coder":
        coder("stop", box.server, "--yes", run=run)
        return True
    _scw("instance", "server", "stop", box.server, f"zone={box.zone}", "-w", run=run)
    return True


def delete(box: Box, run=subprocess.run) -> None:
    """Delete the VM with its IPs and volumes; a running VM is powered off first, as Scaleway requires."""
    if box.provider == "coder":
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


class Keeper:
    """Powers off this machine's boxes once idle; run from the bridge loop, one stop at a time."""

    def __init__(self, idle_seconds: float | None = None, check_seconds: float = CHECK_SECONDS,
                 clock: Callable[[], float] = time.time, stopper: Callable[[Box], bool] = stop,
                 logins: Callable[[Box], list[str]] = ssh_logins):
        self.idle_seconds = idle_minutes() * 60 if idle_seconds is None else idle_seconds
        self.check_seconds, self.clock, self.stopper, self.logins = check_seconds, clock, stopper, logins
        self.last_busy: dict[str, float] = {}
        self.checked = None
        self.worker: threading.Thread | None = None

    def poll(self, client) -> list[str]:
        """Check at most every check_seconds; returns the nodes whose stop it started."""
        boxes = load()
        if not boxes or self.idle_seconds <= 0:
            return []
        now = self.clock()
        if self.checked is not None and now - self.checked < self.check_seconds:
            return []
        if self.worker is not None and self.worker.is_alive():
            return []
        self.checked = now
        sessions = client.request("GET", "/v1/sessions").get("sessions", [])
        idle = idle_boxes(boxes, sessions, self.last_busy, now, self.idle_seconds)
        if idle:
            self.worker = threading.Thread(target=self._stop, args=([boxes[node] for node in idle],), daemon=True)
            self.worker.start()
        return idle

    def _stop(self, boxes: list[Box]) -> None:
        for box in boxes:
            try:
                if logged_in := self.logins(box):
                    logger.info("kept box %s on: %d ssh login(s)", box.node, len(logged_in))
                elif self.stopper(box):
                    logger.info("powered off box %s: no busy session for %.0f min", box.node, self.idle_seconds / 60)
            except (BoxError, subprocess.TimeoutExpired, OSError) as error:
                logger.warning("could not power off box %s: %s", box.node, error)
            # Restart the clock either way: a failed stop is retried after another idle period.
            self.last_busy[box.node] = self.clock()
