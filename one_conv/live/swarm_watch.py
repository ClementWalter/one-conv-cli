"""Keeps a swarm moving without its initiator: `live swarm` starts one watcher per swarm.

Every minute the watcher looks at each member's tmux screen. A member that ended, or that sits on a
prompt nobody answers, is reported to the lead, who replaces it or reassigns its work. A lead that
goes quiet is woken; a lead that is lost is replaced by the first member still working. The
initiator hears from the watcher once at most: when no member is left to lead.

A prompt left open is refused with Escape, the answer that approves nothing and changes no setting.
In `ask` mode prompts belong to the person, so the watcher leaves them open and reports nothing.

Members on other machines are seen through their machine's bridge. A machine that does not answer
says nothing about its members: they are away, not lost, and the lead is told so. They are lost
only once their machine says they ended, or the relay no longer knows the machine. While members
still move, each machine is told that the swarm works, so that it stays on for those who wait.

Of a paused swarm nothing is judged: the watcher only keeps it paused.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import router, spawn, spawn_remote, swarm, swarm_control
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
# Checks without an answer from a member's machine before the lead hears of it.
AWAY_CHECKS = 5
# Checks without an answer from the lead's machine before another member leads meanwhile.
AWAY_LEAD_CHECKS = 20
# Checks after the last movement of any member during which the swarm counts as working.
ACTIVE_CHECKS = 30

waits_on_prompt = spawn.waits_on_prompt


@dataclass
class Sight:
    """What the watcher last saw of one member."""

    screen: str = ""
    mark: str = ""  # changes with the pane; all that is known of a screen on another machine
    prompt: bool = False  # the screen ends on a prompt that Escape refuses
    unchanged: int = 0
    refused: bool = False  # the prompt now on screen already got its Escape
    nudged: bool = False  # a wake-up message was sent to this very screen
    nudged_at: int = 0  # how long the screen had been unchanged by then
    trouble: str = ""  # why the agent cannot take a turn: its login or its model
    trouble_told: bool = False
    lost: bool = False  # ended, or unmoved by Escape or by a wake-up message
    ended: bool = False  # its machine said so
    told: bool = False  # the lead knows it is lost
    away: int = 0  # checks in a row without an answer from its machine
    away_told: bool = False  # the lead knows it is away
    back: bool = False  # it answered again after the lead was told it was away


class Terminal:
    """The members as the watcher reaches them: tmux here, their machine's bridge elsewhere."""

    def survey(self, swarm_id: str, active: bool) -> tuple[list[spawn.Spawned], dict[str, spawn_remote.Look | None]]:
        """Every member and what it shows; None for a member whose machine did not answer."""
        return spawn_remote.survey(swarm_id, active=active)

    def keep_paused(self, swarm_id: str) -> bool:
        """Pause a paused swarm again, since a timer may have woken a member; False when it is not paused."""
        if not swarm_control.is_paused(swarm_id):
            return False
        swarm_control.act(swarm_control.PAUSE, swarm_id, again=True)
        return True

    def refuse(self, row: spawn.Spawned) -> bool:
        """Press Escape in the member's session; False when its machine did not take it."""
        return spawn_remote.press(row)


def _send(address: str, text: str) -> None:
    """A message from the watcher, which is no session: the relay carries one only as from `unknown`."""
    if router.remote_address(spawn_remote.local_address(address))[0]:
        router.send(address, f"From swarm-watch, this swarm's watcher:\n{text}", None, "unknown", reply="none")
    else:
        router.send(address, text, None, "swarm-watch", reply="none")


def _minutes(checks: int) -> int:
    return checks * CHECK_SECONDS // 60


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
        self.since_move = 0
        self.spans = False
        # Members whose machine did not answer when the lead changed: they hear of it once they are back.
        self.missed_lead: set[str] = set()
        # Members whose prompt was refused while no lead could be told.
        self.refused_unreported: list[str] = []
        # The lead as of the last check: its row can vanish, stopped or dropped by its machine.
        self.lead: spawn.Spawned | None = None

    def check(self) -> bool:
        """Looks once at every member and acts; False once there is nobody left to watch."""
        if self.terminal.keep_paused(self.swarm_id):
            return True
        rows, looks = self.terminal.survey(self.swarm_id, self.since_move < ACTIVE_CHECKS)
        if not rows:
            return False
        # Across machines a member is named by the address every machine can write to.
        self.spans = any(spawn_remote.split(row.tmux)[0] for row in rows)
        self.since_move += 1
        lead = swarm.lead_of(rows)
        vanished = self.lead if self.lead is not None and not any(
            row.lead or row.tmux == self.lead.tmux for row in rows) else None
        self.refused_unreported += [row.tmux for row in rows if self._look(row, looks.get(row.tmux), lead)]
        usable = [row for row in rows if row.address and not self._sight(row).lost]
        if not usable:
            self._tell(lead.by or "user", f"Swarm {self.swarm_id} has no working member left. Its goal is unfinished "
                       "unless the lead reported it done: start a new swarm on what remains.")
            return False
        # A member whose machine answers leads before one that may be working unseen.
        present = [row for row in usable if not self._sight(row).away]
        if former := vanished or (lead if lead not in usable else None):
            if not present:
                # Nobody can be told: the first member whose machine answers takes the lead.
                self.lead = former
                return True
            lead = self._hand_over(former, usable, present, "is gone" if vanished else "is lost")
        elif self._sight(lead).away >= AWAY_LEAD_CHECKS and present:
            lead = self._hand_over(lead, usable, present, f"has not answered for {_minutes(self._sight(lead).away)} "
                                   "minutes: its machine is cut off, and it is a member again once it is back")
        for row in usable:
            if row.tmux in self.missed_lead and not self._sight(row).away:
                self.missed_lead.discard(row.tmux)
                self._tell(row.address, f"Swarm {self.swarm_id}: while your machine did not answer, {self._name(lead)} became "
                           "the lead, with the whole role: staffing, direction, and the final report to the task "
                           "initiator. You are a member: do not report to the initiator.")
        self.lead = lead
        # A lead whose machine does not answer is told once it is back, or its successor is.
        if not self._sight(lead).away:
            self._report(lead, rows)
            self._nudge(lead, rows)
        return True

    def _sight(self, row: spawn.Spawned) -> Sight:
        return self.sights.setdefault(row.tmux, Sight())

    def _name(self, row: spawn.Spawned) -> str:
        """What a message calls a member: its address, as its reader can write to it."""
        return (spawn_remote.qualify(row.address) if self.spans else row.address) or row.tmux

    def _look(self, row: spawn.Spawned, seen: spawn_remote.Look | None, lead: spawn.Spawned) -> bool:
        """Updates what is known of a member; True when its open prompt was refused just now."""
        sight = self._sight(row)
        if seen is None:
            # No answer says nothing about the agent: a cut network, a stopped bridge, a machine that is off.
            sight.away += 1
            return False
        if sight.away:
            sight.back, sight.away, sight.away_told = sight.away_told, 0, False
        if not seen.running:
            sight.lost = sight.ended = True
            return False
        told = sight.trouble_told and bool(seen.trouble)
        if (seen.screen, seen.mark) != (sight.screen, sight.mark):
            self.moved_since_nudge |= row is not lead
            self.since_move = 0
            self.sights[row.tmux] = Sight(seen.screen, seen.mark, seen.prompt, back=sight.back, trouble=seen.trouble,
                                          trouble_told=told)
            return False
        sight.trouble, sight.trouble_told = seen.trouble, told
        sight.unchanged += 1
        if sight.nudged and sight.unchanged >= sight.nudged_at + DEAF_CHECKS:
            sight.lost = True
            return False
        if not self.refuse_prompts or not seen.prompt:
            return False
        patience = ATTACHED_PROMPT_CHECKS if seen.attached else PROMPT_CHECKS
        if sight.unchanged < patience:
            return False
        if sight.refused:
            sight.lost = True
            return False
        if not self.terminal.refuse(row):
            return False
        sight.refused = True
        return True

    def _hand_over(self, old: spawn.Spawned, usable: list[spawn.Spawned], present: list[spawn.Spawned],
                   why: str) -> spawn.Spawned:
        """Makes the first member that answers the lead and tells the team; who does not answer hears it later."""
        heir = present[0]
        swarm.make_lead(self.swarm_id, heir.tmux)
        for row in present:
            role = "You lead" if row is heir else f"{self._name(heir)} leads"
            self._tell(row.address, f"Swarm {self.swarm_id}: the lead {self._name(old)} {why}. {role} from now "
                       "on, with the whole role: staffing, direction, and the final report to the task initiator.")
        self.missed_lead = {row.tmux for row in usable if row not in present}
        return heir

    def _report(self, lead: spawn.Spawned, rows: list[spawn.Spawned]) -> None:
        """Tells the lead which members need it, once per incident."""
        lines = [f"- {self._name(row)} sat on a prompt nobody answers. It was refused, so that turn stopped: "
                 "give the work to someone, or fire it." for row in rows if row.tmux in self.refused_unreported]
        self.refused_unreported = []
        for row in rows:
            sight, node = self._sight(row), spawn_remote.split(row.tmux)[0]
            if sight.lost and not sight.told:
                sight.told = True
                lines.append(f"- {self._name(row)} is lost: it {'ended' if sight.ended else 'no longer reacts'}. Clear it with "
                             f"`one-conv live stop {self._name(row)} --yes` and hand its work over.")
            elif sight.away >= AWAY_CHECKS and not sight.away_told and row is not lead:
                sight.away_told = True
                lines.append(f"- {self._name(row)}: its machine {node} has not answered for {_minutes(sight.away)} minutes. "
                             "That is the network, its bridge or its power, not the agent, which may still be working: "
                             f"repair with `one-conv live box check {node} --repair` before replacing anyone.")
            elif sight.back:
                sight.back = False
                lines.append(f"- {self._name(row)} answers again: its machine {node} is back.")
            elif sight.trouble and not sight.trouble_told and row is not lead:
                sight.trouble_told = True
                again = f" `one-conv live box check {node} --repair` gives a box its token again." if (
                    node and spawn.MODEL_REFUSED not in sight.trouble) else ""
                lines.append(f"- {self._name(row)} cannot take a turn: {sight.trouble}.{again} Until then it does "
                             "nothing: send it its work again afterwards, or replace it.")
        if lines:
            self._tell(lead.address, f"Swarm {self.swarm_id}, members that need you:\n" + "\n".join(lines)
                       + "\nHandle it inside the swarm; the initiator does not want to hear about it.")

    def _nudge(self, lead: spawn.Spawned, rows: list[spawn.Spawned]) -> None:
        """Wakes a quiet lead, again only once another member has moved: a finished swarm is left in peace."""
        sight = self._sight(lead)
        if sight.unchanged < QUIET_CHECKS or not self.moved_since_nudge or sight.prompt:
            return
        self.moved_since_nudge = False
        sight.nudged, sight.nudged_at = True, sight.unchanged
        idle = [self._name(row) for row in rows if row is not lead and not self._sight(row).lost
                and self._sight(row).unchanged >= QUIET_CHECKS]
        self._tell(lead.address, f"Swarm {self.swarm_id}: you have been quiet for {_minutes(QUIET_CHECKS)} minutes. Read the "
                   f"board topic `{swarm.topic(self.swarm_id)}` and get the team moving."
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
