"""`one-conv live attach`: find the tmux pane a running agent lives in, so the user's terminal can join it.

An agent is attachable only when its TUI runs in a tmux pane: the pane whose process tree
holds the agent's process. Sessions that report a pid are matched by it. Codex reports none,
since its threads live in a shared app-server daemon, so its TUI is found by the thread id in
its arguments (`codex resume <id>`) or, failing that, as the one codex process in a pane that
works in the thread's folder. Agents `live spawn` started are also found by their recorded
tmux session.
"""

import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import spawn
from .model import LiveSession

logger = logging.getLogger(__name__)

# The executable each harness's TUI runs as, for sessions that report no pid.
BINARIES = {"codex": ("codex",), "cursor": ("agent", "cursor-agent"), "omp": ("omp",), "claude": ("claude",),
            "agy": ("agy",)}
# The Codex daemon holds every thread but has no terminal; it is never the TUI.
DAEMON_ARGS = ("app-server",)
PANE_FORMAT = "#{session_name}\t#{window_index}\t#{pane_index}\t#{pane_id}\t#{pane_pid}"
START_HINT = ("Start agents inside tmux to attach to them later, e.g. `tmux new -s review codex`, "
              "or with `one-conv live spawn`.")


class AttachError(Exception):
    """An agent with no tmux pane to attach to, or several."""


@dataclass(frozen=True)
class Pane:
    session: str
    window: int
    index: int
    id: str
    pid: int

    @property
    def target(self) -> str:
        return f"{self.session}:{self.window}.{self.index}"


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    args: str

    @property
    def binary(self) -> str:
        return Path(self.args.split(None, 1)[0]).name if self.args.strip() else ""


def parse_panes(output: str) -> list[Pane]:
    panes = []
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) != 5:
            continue
        try:
            panes.append(Pane(parts[0], int(parts[1]), int(parts[2]), parts[3], int(parts[4])))
        except ValueError:
            continue
    return panes


def parse_procs(output: str) -> dict[int, Proc]:
    """`ps -axo pid=,ppid=,args=` rows by pid."""
    procs = {}
    for line in output.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        procs[pid] = Proc(pid, ppid, parts[2] if len(parts) > 2 else "")
    return procs


def pane_of(pid: int, panes: list[Pane], procs: dict[int, Proc]) -> Pane | None:
    """The pane whose process tree holds `pid`: the first pane pid among its ancestors, itself included."""
    by_pid = {pane.pid: pane for pane in panes}
    seen = set()
    current = pid
    while current > 1 and current not in seen:
        if current in by_pid:
            return by_pid[current]
        seen.add(current)
        proc = procs.get(current)
        if proc is None:
            return None
        current = proc.ppid
    return None


def tui_candidates(session: LiveSession, panes: list[Pane], procs: dict[int, Proc]) -> list[int]:
    """Processes in a pane that run the session's harness; the daemon excluded."""
    binaries = BINARIES.get(session.harness, ())
    return [proc.pid for proc in procs.values()
            if proc.binary in binaries and not any(arg in proc.args.split() for arg in DAEMON_ARGS)
            and pane_of(proc.pid, panes, procs) is not None]


def session_pids(session: LiveSession, procs: dict[int, Proc], cwds: dict[int, str],
                 candidates: list[int]) -> list[int]:
    """The processes that are this session's TUI: its pid, else its id in the arguments, else its folder."""
    if session.pid:
        return [session.pid] if session.pid in procs else []
    named = [pid for pid in candidates if session.id in procs[pid].args.split()]
    if named:
        return named
    if not session.cwd:
        return []
    wanted = os.path.realpath(session.cwd)
    return [pid for pid in candidates if cwds.get(pid) and os.path.realpath(cwds[pid]) == wanted]


def locate(session: LiveSession, panes: list[Pane], procs: dict[int, Proc], cwds: dict[int, str],
           candidates: list[int]) -> list[Pane]:
    """Every distinct pane holding one of the session's processes."""
    found = []
    for pid in session_pids(session, procs, cwds, candidates):
        pane = pane_of(pid, panes, procs)
        if pane is not None and pane not in found:
            found.append(pane)
    return found


def _run(argv: list[str]) -> str:
    try:
        result = subprocess.run(argv, check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        logger.debug("%s failed: %s", argv[0], error)
        return ""
    return result.stdout if result.returncode == 0 else ""


def list_panes() -> list[Pane]:
    """Every pane of the tmux server; empty when tmux is missing or no server runs."""
    return parse_panes(_run(["tmux", "list-panes", "-a", "-F", PANE_FORMAT]))


def list_procs() -> dict[int, Proc]:
    return parse_procs(_run(["ps", "-axo", "pid=,ppid=,args="]))


def cwds_of(pids: list[int]) -> dict[int, str]:
    """Working folders of `pids`: /proc on Linux, one `lsof` call elsewhere."""
    if not pids:
        return {}
    if Path("/proc/self/cwd").exists():
        found = {}
        for pid in pids:
            try:
                found[pid] = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                continue
        return found
    found, current = {}, None
    # -F pn prints `p<pid>` then `n<path>` lines per process.
    for line in _run(["lsof", "-a", "-d", "cwd", "-p", ",".join(map(str, pids)), "-Fpn"]).splitlines():
        if line.startswith("p"):
            current = int(line[1:])
        elif line.startswith("n") and current is not None:
            found[current] = line[1:]
    return found


@dataclass
class Snapshot:
    """The tmux panes and process table, read once for every session to match."""

    panes: list[Pane]
    procs: dict[int, Proc]
    cwds: dict[int, str]
    candidates: dict[str, list[int]]

    @classmethod
    def take(cls, sessions: list[LiveSession]) -> "Snapshot":
        panes = list_panes()
        if not panes:
            return cls([], {}, {}, {})
        procs = list_procs()
        harnesses = {s.harness for s in sessions if not s.pid}
        candidates = {harness: tui_candidates(LiveSession(harness, ""), panes, procs) for harness in harnesses}
        return cls(panes, procs, cwds_of(sorted({pid for pids in candidates.values() for pid in pids})), candidates)

    def panes_for(self, session: LiveSession) -> list[Pane]:
        if not self.panes:
            return []
        return locate(session, self.panes, self.procs, self.cwds, self.candidates.get(session.harness, []))


def _spawned_pane(session: LiveSession, panes: list[Pane]) -> Pane | None:
    """The first pane of the tmux session `live spawn` recorded for this address."""
    for row in spawn.load_registry().values():
        if row.address == session.address:
            return next((pane for pane in panes if pane.session == row.tmux), None)
    return None


def find_pane(session: LiveSession) -> Pane:
    """The one pane `session` runs in; AttachError when there is none or several."""
    snapshot = Snapshot.take([session])
    if not snapshot.panes:
        raise AttachError(f"no tmux server runs on this machine, so {session.address} is not in a tmux pane. "
                          + START_HINT)
    found = snapshot.panes_for(session) or [pane for pane in [_spawned_pane(session, snapshot.panes)] if pane]
    if len(found) > 1:
        listing = "\n".join(f"  {pane.target}" for pane in found)
        raise AttachError(f"{session.address} matches several tmux panes:\n{listing}\n"
                          f"Attach to one yourself: tmux attach -t <target>")
    if not found:
        what = f"its process (pid {session.pid})" if session.pid else f"no {session.harness} process working in {session.cwd}"
        raise AttachError(f"{session.address} is not running in any tmux pane ({what} has no tmux ancestor), "
                          f"so there is no terminal to attach to. " + START_HINT)
    return found[0]


def attach_argv(pane: Pane, inside_tmux: bool) -> list[list[str]]:
    """The tmux commands that show `pane`: focus it in its session, then join or switch to that session."""
    focus = [["tmux", "select-window", "-t", pane.id], ["tmux", "select-pane", "-t", pane.id]]
    join = ["tmux", "switch-client", "-t", f"={pane.session}"] if inside_tmux \
        else ["tmux", "attach-session", "-t", f"={pane.session}"]
    return [*focus, join]


def attach(pane: Pane) -> None:
    """Show `pane` in this terminal; outside tmux this process becomes `tmux attach` and never returns."""
    *focus, join = attach_argv(pane, bool(os.environ.get("TMUX")))
    for argv in focus:
        subprocess.run(argv, check=False, capture_output=True, timeout=30)
    if os.environ.get("TMUX"):
        result = subprocess.run(join, check=False, capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise AttachError(f"tmux could not switch to {pane.target}: {result.stderr.strip()}")
        return
    os.execvp(join[0], join)
