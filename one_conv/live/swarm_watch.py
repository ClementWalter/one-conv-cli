"""Keeps a swarm moving without its initiator: `live swarm` starts one watcher per swarm.

Every minute the watcher looks at each member's tmux screen. A member that ended, or that sits on a
prompt nobody answers, is reported to the lead, who replaces it or reassigns its work. A lead that
goes quiet is woken; a lead that is lost is replaced by the first member still working. The
initiator hears from the watcher once at most: when no member is left to lead.

A prompt left open is refused with Escape, the answer that approves nothing and changes no setting.
In `ask` mode prompts belong to the person, so the watcher leaves them open and reports nothing.
"""

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import router, spawn, swarm
from .service import LAUNCHER

logger = logging.getLogger(__name__)

CHECK_SECONDS = 60
# Unchanged checks before a prompt counts as unanswered; longer while a terminal is attached to it.
PROMPT_CHECKS = 2
ATTACHED_PROMPT_CHECKS = 15
# Unchanged checks before a lead counts as quiet.
QUIET_CHECKS = 15
# Further unchanged checks after a wake-up message before a quiet lead counts as lost.
DEAF_CHECKS = 5
# Footer lines a prompt can take; text higher on the screen is conversation.
FOOTER_LINES = 6

_PROMPT = re.compile(r"\besc to (?:cancel|skip|go back|dismiss)\b|\(esc or ", re.IGNORECASE)
_WORKING = re.compile(r"\besc to interrupt\b", re.IGNORECASE)


def waits_on_prompt(screen: str) -> bool:
    """Whether the screen ends on a prompt that Escape refuses, rather than on a turn Escape would interrupt."""
    footer = "\n".join(screen.splitlines()[-FOOTER_LINES:])
    return bool(_PROMPT.search(footer)) and not _WORKING.search(footer)


@dataclass
class Sight:
    """What the watcher last saw of one member."""

    screen: str = ""
    unchanged: int = 0
    refused: bool = False  # the prompt now on screen already got its Escape
    nudged: bool = False  # a wake-up message was sent to this very screen
    lost: bool = False  # ended, or unmoved by Escape or by a wake-up message
    told: bool = False  # the lead knows it is lost


class Terminal:
    """The tmux side of the watcher."""

    def running(self, name: str) -> bool:
        return spawn.tmux_taken(name)

    def screen(self, name: str) -> str:
        return spawn.screen(name, lines=60)

    def attached(self, name: str) -> bool:
        return spawn.attached(name)

    def refuse(self, name: str) -> None:
        spawn.press(name, "Escape")


def _send(address: str, text: str) -> None:
    router.send(address, text, None, "swarm-watch", reply="none")


class Watch:
    """One swarm's watcher; `check` is one look at every member."""

    def __init__(self, swarm_id: str, refuse_prompts: bool = True, terminal: Terminal | None = None,
                 send: Callable[[str, str], None] = _send):
        self.swarm_id = swarm_id
        self.refuse_prompts = refuse_prompts
        self.terminal = terminal or Terminal()
        self.send = send
        self.sights: dict[str, Sight] = {}
        self.moved_since_nudge = True

    def check(self) -> bool:
        """Looks once at every member and acts; False once there is nobody left to watch."""
        registry = spawn.load_registry()
        # A member held on a start-up prompt registers late.
        spawn.claim_addresses(registry, router.list_all)
        rows = swarm.members_of(self.swarm_id, registry)
        if not rows:
            return False
        lead = swarm.lead_of(rows)
        refused = [row for row in rows if self._look(row, lead)]
        usable = [row for row in rows if row.address and not self._sight(row).lost]
        if not usable:
            self._tell(lead.by or "user", f"Swarm {self.swarm_id} has no working member left. Its goal is unfinished "
                       "unless the lead reported it done: start a new swarm on what remains.")
            return False
        if lead not in usable:
            lead = self._hand_over(lead, usable)
        self._report(lead, rows, refused)
        self._nudge(lead, rows)
        return True

    def _sight(self, row: spawn.Spawned) -> Sight:
        return self.sights.setdefault(row.tmux, Sight())

    def _look(self, row: spawn.Spawned, lead: spawn.Spawned) -> bool:
        """Updates what is known of a member; True when its open prompt was refused just now."""
        sight = self._sight(row)
        if not self.terminal.running(row.tmux):
            sight.lost = True
            return False
        screen = self.terminal.screen(row.tmux)
        if screen != sight.screen:
            self.moved_since_nudge |= row is not lead
            self.sights[row.tmux] = Sight(screen)
            return False
        sight.unchanged += 1
        if sight.nudged and sight.unchanged >= QUIET_CHECKS + DEAF_CHECKS:
            sight.lost = True
            return False
        if not self.refuse_prompts or not waits_on_prompt(screen):
            return False
        patience = ATTACHED_PROMPT_CHECKS if self.terminal.attached(row.tmux) else PROMPT_CHECKS
        if sight.unchanged < patience:
            return False
        if sight.refused:
            sight.lost = True
            return False
        self.terminal.refuse(row.tmux)
        sight.refused = True
        return True

    def _hand_over(self, old: spawn.Spawned, usable: list[spawn.Spawned]) -> spawn.Spawned:
        heir = usable[0]
        swarm.make_lead(self.swarm_id, heir.tmux)
        for row in usable:
            role = "You lead" if row is heir else f"{heir.address} leads"
            self._tell(row.address, f"Swarm {self.swarm_id}: the lead {old.address or old.tmux} is lost. {role} from now "
                       "on, with the whole role: staffing, direction, and the final report to the task initiator.")
        return heir

    def _report(self, lead: spawn.Spawned, rows: list[spawn.Spawned], refused: list[spawn.Spawned]) -> None:
        """Tells the lead which members need it, once per incident."""
        lines = [f"- {row.address or row.tmux} sat on a prompt nobody answers. It was refused, so that turn stopped: "
                 "give the work to someone, or fire it." for row in refused]
        for row in rows:
            sight = self._sight(row)
            if sight.lost and not sight.told:
                sight.told = True
                lines.append(f"- {row.address or row.tmux} is lost: it ended or no longer reacts. Clear it with "
                             f"`one-conv live stop {row.tmux} --yes` and hand its work over.")
        if lines:
            self._tell(lead.address, f"Swarm {self.swarm_id}, members that need you:\n" + "\n".join(lines)
                       + "\nHandle it inside the swarm; the initiator does not want to hear about it.")

    def _nudge(self, lead: spawn.Spawned, rows: list[spawn.Spawned]) -> None:
        """Wakes a quiet lead, again only once another member has moved: a finished swarm is left in peace."""
        sight = self._sight(lead)
        if sight.unchanged < QUIET_CHECKS or not self.moved_since_nudge or waits_on_prompt(sight.screen):
            return
        self.moved_since_nudge = False
        sight.nudged = True
        idle = [row.address or row.tmux for row in rows if row is not lead and not self._sight(row).lost
                and self._sight(row).unchanged >= QUIET_CHECKS]
        minutes = QUIET_CHECKS * CHECK_SECONDS // 60
        self._tell(lead.address, f"Swarm {self.swarm_id}: you have been quiet for {minutes} minutes. Read the board topic "
                   f"`{swarm.topic(self.swarm_id)}` and get the team moving."
                   + (f" Quiet as well: {', '.join(idle)}." if idle else "")
                   + " If you only wait for a running command, or the goal is reported done, do nothing.")

    def _tell(self, address: str, text: str) -> None:
        try:
            self.send(address, text)
        except (router.LiveError, RuntimeError, OSError):
            # An unreachable member shows as lost on a later check.
            logger.warning("swarm %s: could not message %s", self.swarm_id, address)


def session_name(swarm_id: str) -> str:
    """The watcher's tmux session; not `swarm-…`, which names members."""
    return f"watch-{swarm_id}"


def start(swarm_id: str, mode: str) -> None:
    """Runs the watcher in its own tmux session, which ends with the swarm."""
    spawn.start_detached(session_name(swarm_id), [str(LAUNCHER), "live", "swarm-watch", swarm_id, "--mode", mode])


def run(swarm_id: str, mode: str, sleep: Callable[[float], None] = time.sleep) -> None:
    watch = Watch(swarm_id, refuse_prompts=mode != "ask")
    while watch.check():
        sleep(CHECK_SECONDS)
