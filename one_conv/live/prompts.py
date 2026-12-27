"""Refuses the questions nobody will answer, seconds after they appear, and sends the agent on.

An agent in `auto` or `yolo` mode has no person at its screen, yet its harness can still ask: an
organization's policy, a file outside the folder, a command its reviewer holds back. Escape, or
the menu's own No where Escape does nothing, approves nothing. The agent is then told to go on, since a refusal ends its turn.

Each machine minds its own screens: a swarm's watcher on the machine it runs on, the bridge everywhere
else. The watcher's slower check stays behind both, for a machine whose bridge is older or down.
"""

import logging
import threading
from collections.abc import Callable

from . import charter, router, spawn, spawn_remote

logger = logging.getLogger(__name__)

GLANCE_SECONDS = 5.0
# What a watcher that glances notes on its own tmux session, in place of an agent's mode.
GLANCES = "glances"
GO_ON = ("You asked for a permission. Nobody answers questions here, so it was refused, and asking again ends the same way. "
         "Go on now, another way: one simple command at a time, files inside your folder, the one-conv tools instead of "
         "`one-conv` in the shell. If a step cannot do without that permission, hand it to a teammate whose coding tool does "
         "not ask, with a post addressed to them on the board, and do the rest of your work meanwhile.")


def _tell(address: str, text: str) -> None:
    router.send(address, text, None, "swarm-watch", reply="none")


class Refuser:
    """Looks at the agents of this machine; `glance` refuses each question that was there at the last glance too."""

    def __init__(self, tell: Callable[[str, str], None] = _tell):
        self.tell = tell
        self.open: dict[str, str] = {}  # tmux session -> the question on its screen at the last glance
        self.refused: dict[str, tuple[str, int]] = {}  # tmux session -> the question that was refused, and how often

    def glance(self, minded: Callable[[spawn.Spawned], bool]) -> list[str]:
        """The tmux sessions whose question was refused now, among the agents `minded` says yes to."""
        waiting, done, running = {}, [], spawn.running()
        for name, row in spawn.load_registry().items():
            if spawn_remote.split(name)[0] or name not in running or row.paused or not minded(row):
                continue
            text = spawn.screen(name, lines=spawn_remote.SCREEN_LINES)
            if not spawn.waits_on_prompt(text) or mode_of(row, running[name]) not in ("auto", "yolo"):
                continue
            waiting[name] = text
            question, times = self.refused.get(name, ("", 0))
            times = times if question == text else 0
            # A question that Escape did not close gets its own No, once.
            key = spawn.refusal(text, again=times == 1)
            if self.open.get(name) == text and (times == 0 or (times == 1 and key != "Escape")) and self._refuse(row, key, times == 0):
                done.append(name)
                self.refused[name] = (text, times + 1)
        self.refused = {name: seen for name, seen in self.refused.items() if name in waiting}
        self.open = waiting
        return done

    def _refuse(self, row: spawn.Spawned, key: str, first: bool) -> bool:
        # A person at the terminal may be reading it; a harness out of credit offers a menu that cures nothing.
        if spawn.attached(row.tmux) or spawn_remote.look(row.tmux, 0, row.harness, row.address).spent is not None:
            return False
        spawn.press(row.tmux, key)
        if row.address and first:
            try:
                self.tell(row.address, GO_ON)
            except (router.LiveError, RuntimeError, OSError) as error:
                logger.warning("could not tell %s that its question was refused: %s", row.address, error)
        return True


def mode_of(row: spawn.Spawned, noted: str) -> str:
    """How the agent approves: `noted` on its tmux session, else its registry row, which an older version may have cut, else its swarm's."""
    if mode := noted or row.mode:
        return mode
    founded = charter.load(row.swarm) if row.swarm else None
    return founded.mode if founded else ""


def watched_here(row: spawn.Spawned) -> bool:
    """Whether the agent's swarm has a watcher on this machine that glances at questions; one from an older version does not."""
    from . import swarm_watch
    return bool(row.swarm) and spawn.running().get(swarm_watch.session_name(row.swarm)) == GLANCES


class Guard:
    """The bridge's thread for the swarm members of this machine whose watcher runs on another one."""

    def __init__(self, seconds: float = GLANCE_SECONDS):
        self.seconds, self.refuser, self.stopped = seconds, Refuser(), threading.Event()
        self.thread = threading.Thread(target=self._run, name="prompts", daemon=True)

    def _run(self) -> None:
        while not self.stopped.wait(self.seconds):
            try:
                self.refuser.glance(lambda row: bool(row.swarm) and not watched_here(row))
            except (OSError, RuntimeError) as error:
                # One failed look must not leave every later question open.
                logger.warning("prompts: %s", error)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stopped.set()
        if self.thread.is_alive():
            self.thread.join(timeout=10)
