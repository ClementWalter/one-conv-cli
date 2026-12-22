"""A machine-wide queue for heavy commands, so agents that build at the same time do not starve each other.

At most `slot_count()` commands run at once, first come first served, each on its share of the cores
and at a lower priority than the user's own apps. A command waits as a ticket: a file in the queue
folder that its process keeps locked. The kernel drops the lock with the process, so a killed agent
never leaves a slot taken; whoever looks at the queue next removes the ticket and stops the command
it left running.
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

from .model import live_home

try:
    import fcntl
except ImportError:  # Windows has no flock; the commands refuse to run there.
    fcntl = None

CORES_PER_SLOT = 6
POLL_SECONDS = 0.5
# A command told to stop gets this long before it is killed.
GRACE_SECONDS = 10.0
NICENESS = 10
SLOTS_ENV = "ONE_CONV_SLOTS"
# Set for a command that already holds a slot: a nested `live run` would wait for itself.
INSIDE_ENV = "ONE_CONV_INSIDE_SLOT"
# Tools that otherwise start one job per core, whatever else runs.
JOB_ENVS = ("CARGO_BUILD_JOBS", "NEXTEST_TEST_THREADS", "RAYON_NUM_THREADS", "CMAKE_BUILD_PARALLEL_LEVEL",
            "GOMAXPROCS", "PYTEST_XDIST_AUTO_NUM_WORKERS")


class SlotError(Exception):
    """The queue cannot be used here."""


@dataclass
class Ticket:
    """One command in the queue; `lane` numbers its slot once it runs and stays None while it waits."""

    label: str
    cwd: str
    by: str
    queued: float
    alone: bool = False
    lane: int | None = None
    started: float = 0.0
    child: int = 0
    child_born: str = ""


def cores() -> int:
    return os.cpu_count() or 1


def slot_count() -> int:
    """How many heavy commands may run at once."""
    try:
        return max(1, int(os.environ[SLOTS_ENV]))
    except (KeyError, ValueError):
        return max(1, cores() // CORES_PER_SLOT)


def queue_dir() -> Path:
    return live_home() / "slots"


def share(environ: dict, alone: bool = False) -> dict[str, str]:
    """`environ` with every job count the caller left open set to one slot's share of the cores."""
    jobs = str(cores() if alone else max(1, cores() // slot_count()))
    return {**dict.fromkeys(JOB_ENVS, jobs), **environ, INSIDE_ENV: "1"}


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
            ticket = Ticket(**json.loads(path.read_text()))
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


def _free_lane(mine: Path, rows: dict[Path, Ticket], count: int) -> int | None:
    """The slot `mine` may take now, or None while it has to wait."""
    running = [row for row in rows.values() if row.lane is not None]
    first = next(path for path, row in rows.items() if row.lane is None)
    if first != mine or any(row.alone for row in running) or len(running) >= count:
        return None
    if rows[mine].alone and running:
        return None
    return min(set(range(count)) - {row.lane for row in running}, default=None)


class Slot:
    """A slot this process holds."""

    def __init__(self, path: Path, ticket: Ticket):
        self.path = path
        self.ticket = ticket

    @property
    def lane(self) -> int:
        return self.ticket.lane or 0

    def save(self) -> None:
        # In place: the lock belongs to this very file.
        with self.path.open("r+") as handle:
            handle.write(json.dumps(asdict(self.ticket)))
            handle.truncate()

    def run(self, argv: list[str], cwd: str, environ: dict, output=None) -> int:
        """Runs `argv` in this slot and returns its exit code; signals this process gets go to the command."""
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
            child = subprocess.Popen(["nice", "-n", str(NICENESS), *argv], cwd=cwd, env=share(environ, self.ticket.alone),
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
         waiting: Callable[[list[Ticket]], None] = lambda ahead: None) -> Iterator[Slot]:
    """A slot, once it is this caller's turn; `waiting` hears once which commands are ahead."""
    ticket = Ticket(label, cwd, by, time.time(), alone)
    with _guard() as folder:
        # Zero-padded, so the names sort by age.
        path = folder / f"{time.time_ns():020d}-{os.getpid()}.ticket"
        handle = path.open("w")
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(json.dumps(asdict(ticket)))
        handle.flush()
    slot, told = Slot(path, ticket), False
    try:
        while True:
            with _guard() as folder:
                rows = _read(folder)
                lane = _free_lane(path, rows, slot_count())
                if lane is not None:
                    ticket.lane, ticket.started = lane, time.time()
                    slot.save()
                    break
                ahead = [row for other, row in rows.items() if other < path]
            if not told:
                waiting(ahead)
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
