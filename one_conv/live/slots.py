"""A machine-wide queue for heavy commands, so agents that build at the same time do not starve each other.

The oldest waiting command starts as soon as the machine has room: enough idle CPU, enough free
memory, and a few seconds since the last start, so that command shows its real load first. How many
run at once is never fixed, and the kernel shares the cores among them. One command always runs,
however busy the rest of the machine is, so the queue keeps moving.

A command waits as a ticket: a file in the queue folder that its process keeps locked. The kernel
drops the lock with the process, so a killed agent never blocks the queue; whoever looks at it next
removes the ticket and stops the command it left running.
"""

import json
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from . import machine
from .model import live_home

try:
    import fcntl
except ImportError:  # Windows has no flock; the commands refuse to run there.
    fcntl = None

POLL_SECONDS = 0.5
# A command told to stop gets this long before it is killed.
GRACE_SECONDS = 10.0
NICENESS = 10
# Set for a command that already left the queue: a nested `live run` would wait for itself.
INSIDE_ENV = "ONE_CONV_INSIDE_SLOT"
MEASURING = "measuring the load"
LOAD_SECONDS = 1.0


class SlotError(Exception):
    """The queue cannot be used here."""


@dataclass
class Ticket:
    """One command in the queue; `started` stays 0 while it waits."""

    label: str
    cwd: str
    by: str
    queued: float
    alone: bool = False
    started: float = 0.0
    child: int = 0
    child_born: str = ""

    @property
    def running(self) -> bool:
        return self.started > 0


@dataclass(frozen=True)
class Limits:
    """What the machine must have free before one more command starts, and how long the last one gets to show its load."""

    every: float
    cpu: float
    memory: float


def limits() -> Limits:
    def setting(name: str, default: float) -> float:
        try:
            return max(0.0, float(os.environ[name]))
        except (KeyError, ValueError):
            return default
    return Limits(setting("ONE_CONV_QUEUE_EVERY", 10), setting("ONE_CONV_QUEUE_MIN_CPU", 25),
                  setting("ONE_CONV_QUEUE_MIN_MEMORY", 20))


def shortage(idle: float | None, memory: float | None, need: Limits) -> str:
    """What the machine lacks for one more command, or "" when it has room; an unknown reading never counts as room."""
    if idle is None or memory is None:
        return MEASURING
    if idle < need.cpu:
        return f"CPU {idle:.0f}% idle, needs {need.cpu:.0f}%"
    if memory < need.memory:
        return f"memory {memory:.0f}% free, needs {need.memory:.0f}%"
    return ""


def load() -> tuple[float | None, float | None]:
    """Idle CPU over the next second and free memory, in percent."""
    before = machine.cpu_ticks()
    time.sleep(LOAD_SECONDS)
    after = machine.cpu_ticks()
    return machine.idle_percent(before, after) if before and after else None, machine.memory_free_percent()


def queue_dir() -> Path:
    return live_home() / "slots"


def _born(pid: int) -> str:
    """When process `pid` started, which tells it from a later process with the same number."""
    return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                          check=False).stdout.strip()


def _signal_group(pid: int, number: int) -> None:
    try:
        os.killpg(pid, number)
    except (ProcessLookupError, PermissionError):
        pass


@contextmanager
def _guard() -> Iterator[Path]:
    """The queue folder, for this process alone."""
    if fcntl is None:
        raise SlotError("the build queue needs macOS or Linux.")
    folder = queue_dir()
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "queue.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield folder


@contextmanager
def quiet() -> Iterator[None]:
    """No queued command holds the queue's lock meanwhile, so one stopped now cannot keep the others out."""
    if fcntl is None:
        yield
        return
    with _guard():
        yield


def frozen(paths: list[Path]) -> set[Path]:
    """The tickets whose process is stopped, as those of a paused agent are."""
    pids = {path: path.stem.rpartition("-")[2] for path in paths}
    listed = subprocess.run(["ps", "-o", "pid=,stat=", "-p", ",".join(pids.values())], capture_output=True, text=True, check=False)
    stopped = {pid for pid, state in (line.split() for line in listed.stdout.splitlines()) if state.startswith("T")}
    return {path for path, pid in pids.items() if pid in stopped}


def _abandoned(path: Path) -> bool:
    with path.open() as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def _read(folder: Path) -> dict[Path, Ticket]:
    """Every live ticket, oldest first; removes the ones whose process is gone. Call under `_guard`."""
    found = {}
    for path in sorted(folder.glob("*.ticket")):
        try:
            row = json.loads(path.read_text())
            # Another version's process may have written it, with fields this one does not know.
            ticket = Ticket(**{name: row[name] for name in Ticket.__dataclass_fields__ if name in row})
        except (ValueError, TypeError):
            ticket = None
        if not _abandoned(path):
            if ticket:
                found[path] = ticket
            continue
        # A command that outlived its runner would keep writing to a checkout the next one uses.
        if ticket and ticket.child and _born(ticket.child) == ticket.child_born != "":
            _signal_group(ticket.child, signal.SIGKILL)
        path.unlink()
    return found


def tickets() -> list[Ticket]:
    """The commands running and waiting now, oldest first."""
    with _guard() as folder:
        return list(_read(folder).values())


def blocker(mine: Path, rows: dict[Path, Ticket], now: float, need: Limits, lack: str) -> str:
    """Why `mine` may not start now, or "" when it may; `lack` is what the machine is short of.

    `rows` leaves out frozen commands, which use nothing and cannot take their turn.
    """
    if next(path for path, row in rows.items() if not row.running) != mine:
        return "others are ahead"
    running = [row for row in rows.values() if row.running]
    if not running:
        return ""
    if rows[mine].alone or any(row.alone for row in running):
        return "one of them needs the machine alone"
    if now - max(row.started for row in running) < need.every:
        return "the last command is still ramping up"
    return lack


class Slot:
    """This process's place among the running commands."""

    def __init__(self, path: Path, ticket: Ticket):
        self.path = path
        self.ticket = ticket

    def save(self) -> None:
        # In place: the lock belongs to this very file.
        with self.path.open("r+") as handle:
            handle.write(json.dumps(asdict(self.ticket)))
            handle.truncate()

    def run(self, argv: list[str], cwd: str, environ: dict, output=None) -> int:
        """Runs `argv` and returns its exit code; signals this process gets go to the command."""
        child: subprocess.Popen | None = None
        received = 0
        stopped_at = 0.0

        def forward(number, _frame):
            nonlocal received, stopped_at
            received, stopped_at = number, stopped_at or time.monotonic()
            if child:
                _signal_group(child.pid, number)

        previous = {number: signal.signal(number, forward) for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            # Its own process group, so stopping it also stops the compilers and tests it started.
            child = subprocess.Popen(["nice", "-n", str(NICENESS), *argv], cwd=cwd, env={**environ, INSIDE_ENV: "1"},
                                     stdout=output, stderr=subprocess.STDOUT if output else None, start_new_session=True)
            if received:
                _signal_group(child.pid, received)
            with _guard():
                self.ticket.child, self.ticket.child_born = child.pid, _born(child.pid)
                self.save()
            while True:
                try:
                    code = child.wait(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    if received and time.monotonic() - stopped_at > GRACE_SECONDS:
                        _signal_group(child.pid, signal.SIGKILL)
        finally:
            if child and (received or child.poll() is None):
                _signal_group(child.pid, signal.SIGKILL)
            for number, handler in previous.items():
                signal.signal(number, handler)
        if received:
            return 128 + received
        return 128 - code if code < 0 else code


@contextmanager
def hold(label: str, cwd: str, by: str, alone: bool = False,
         waiting: Callable[[list[Ticket], str], None] = lambda ahead, why: None) -> Iterator[Slot]:
    """A slot, once the machine has room for this caller; `waiting` hears once which commands are ahead and why it waits."""
    ticket = Ticket(label, cwd, by, time.time(), alone)
    with _guard() as folder:
        # Zero-padded, so the names sort by age.
        path = folder / f"{time.time_ns():020d}-{os.getpid()}.ticket"
        handle = path.open("w")
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(json.dumps(asdict(ticket)))
        handle.flush()
    slot, told, meter, need = Slot(path, ticket), False, machine.Meter(), limits()
    try:
        while True:
            lack = shortage(meter.idle(), machine.memory_free_percent(), need)
            with _guard() as folder:
                rows = _read(folder)
                for stopped in frozen([*rows]):
                    del rows[stopped]
                why = blocker(path, rows, time.time(), need, lack)
                if not why:
                    ticket.started = time.time()
                    slot.save()
                    break
                ahead = [row for other, row in rows.items() if other < path]
            # Most commands start right after the first measure; only a real wait is worth a word.
            if not told and why != MEASURING:
                waiting(ahead, why)
                told = True
            time.sleep(POLL_SECONDS)
        yield slot
    finally:
        with _guard():
            path.unlink(missing_ok=True)
        handle.close()


def missing(argv: list[str]) -> bool:
    """Whether the command names no program."""
    return shutil.which(argv[0]) is None
