"""Refuses the questions nobody will answer, seconds after they appear, and sends the agent on.

An agent in `auto` or `yolo` mode has no person at its screen, yet its harness can still ask: an
organization's policy, a file outside the folder, a command its reviewer holds back. Escape
approves nothing. The agent is then told to go on, since a refusal ends its turn.

Each machine minds its own screens: a swarm's watcher on the machine it runs on, the bridge everywhere
else. The watcher's slower check stays behind both, for a machine whose bridge is older or down.
"""

import logging
import threading
from collections.abc import Callable

from . import router, spawn, spawn_remote

logger = logging.getLogger(__name__)

GLANCE_SECONDS = 5.0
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
        self.refused: dict[str, str] = {}  # tmux session -> the question that got its Escape

    def glance(self, minded: Callable[[spawn.Spawned], bool]) -> list[str]:
        """The tmux sessions whose question was refused now, among the agents `minded` says yes to."""
        waiting, done = {}, []
        for name, row in spawn.load_registry().items():
            if spawn_remote.split(name)[0] or row.mode not in ("auto", "yolo") or row.paused or not minded(row):
                continue
            text = spawn.screen(name, lines=spawn_remote.SCREEN_LINES)
            if not spawn.waits_on_prompt(text):
                continue
            waiting[name] = text
            if self.open.get(name) == text and self.refused.get(name) != text and self._refuse(row):
                done.append(name)
        self.refused = {name: text for name, text in self.refused.items() if name in waiting} | {name: waiting[name] for name in done}
        self.open = waiting
        return done

    def _refuse(self, row: spawn.Spawned) -> bool:
        # A person at the terminal may be reading it; a harness out of credit offers a menu that cures nothing.
        if spawn.attached(row.tmux) or spawn_remote.look(row.tmux, 0, row.harness, row.address).spent is not None:
            return False
        spawn.press(row.tmux, "Escape")
        if row.address:
            try:
                self.tell(row.address, GO_ON)
            except (router.LiveError, RuntimeError, OSError) as error:
                logger.warning("could not tell %s that its question was refused: %s", row.address, error)
        return True


def watched_here(row: spawn.Spawned) -> bool:
    """Whether the agent's swarm has its watcher on this machine."""
    from . import swarm_watch
    return bool(row.swarm) and spawn.tmux_taken(swarm_watch.session_name(row.swarm))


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
