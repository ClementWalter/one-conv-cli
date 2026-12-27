"""Keeps a swarm moving without its initiator: `live swarm` starts one watcher per swarm.

Every minute the watcher looks at each member's tmux screen. A member that ended, or that sits on a
prompt nobody answers, is reported to the lead, who replaces it or reassigns its work. A lead that
goes quiet is woken; a lead that is lost is replaced by the first member still working. The
initiator hears from the watcher once at most: when no member is left to lead.

A question on a member's screen is refused with Escape, the answer that approves nothing and changes no
setting: within seconds, by prompts.py, which also sends the member on. The check here is the net below
it, for a machine that did not. In `ask` mode questions belong to the person, so the watcher leaves them open.

Members on other machines are seen through their machine's bridge. A machine that does not answer
says nothing about its members: they are away, not lost, and the lead is told so. They are lost
only once their machine says they ended, or the relay no longer knows the machine. While members
still move, each machine is told that the swarm works, so that it stays on for those who wait.

A member whose subscription ran out of credit is no trouble of its own: another agent takes over from it,
on another subscription, in the same folder (see relief.py). No agent is needed for that, since the
lead often sits on the same empty subscription. If nobody can take over, the member is woken once its
credit is back; so is one that was relieved, which is then free for other work.

The watcher also reads the swarm's board as a sample (see pulse.py) and tells the lead, once each, what goes in
circles: claims whose voters contradict each other, subjects discussed without an outcome, a search that
finds nothing new.

Of a paused swarm nothing is judged: the watcher only keeps it paused.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from .. import board
from . import prompts, pulse, relief, remote, router, spawn, spawn_remote, subs, swarm, swarm_control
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
# Checks between two attempts to relieve a member, and between two looks at what the subscriptions have left.
CREDIT_CHECKS = 10
# Checks between two readings of the swarm's board.
PULSE_CHECKS = 10
# A member whose credit is back this soon waits for it: a successor needs as long to catch up.
SHORT_WAIT_SECONDS = 600
# Seconds after a limit starts over before its members are woken: clocks differ.
RESET_MARGIN = 60
# Checks a woken member gets to take the turn that shows whether its credit is back.
WAKING_CHECKS = 3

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
    spent: float | None = None  # its subscription refused its last turn: until when, 0 when nothing says
    model_only: bool = False  # only its model's own limit did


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

    def subscriptions(self, node: str) -> list[subs.Sub]:
        """What the harnesses of a machine have left; empty when it cannot tell."""
        return spawn_remote.subscriptions(node)

    def relieve(self, row: spawn.Spawned, facts: relief.Facts, backups: list[swarm.Member], mode: str, until: float,
                model_only: bool) -> spawn.Spawned:
        """The agent that took over from `row`; `remote.Refused` when nobody can."""
        return relief.anywhere(row, facts, backups, mode, until, model_only)

    def reinstate(self, row: spawn.Spawned) -> bool:
        return spawn_remote.reinstate(row)

    def posts(self, swarm_id: str) -> list[dict]:
        """Every post of the swarm's board topic."""
        return board.read_all(swarm.topic(swarm_id))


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

    def __init__(self, swarm_id: str, mode: str = "yolo", terminal: Terminal | None = None,
                 send: Callable[[str, str], None] = _send, backups: list[swarm.Member] | None = None,
                 now: Callable[[], float] = time.time):
        self.swarm_id = swarm_id
        self.mode = mode
        self.refuse_prompts = mode != "ask"
        # Who may take over from a member without credit: None for the lineup, then any harness.
        self.backups = backups
        self.now = now
        self.checks = 0
        # Per member without credit: the check at which another attempt to relieve or wake it is due.
        self.credit_due: dict[str, int] = {}
        self.woken: dict[str, int] = {}
        # What the lead is to hear about credit, kept while no lead can be told.
        self.credit_news: list[str] = []
        self.told_spent: set[str] = set()
        self.told_low: set[tuple] = set()
        self.told_still = False
        self.told_pulse: set[str] = set()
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
        self.checks += 1
        lead = swarm.lead_of(rows)
        vanished = self.lead if self.lead is not None and not any(
            row.lead or row.tmux == self.lead.tmux for row in rows) else None
        self.refused_unreported += [row.tmux for row in rows if self._look(row, looks.get(row.tmux), lead)]
        rows = self._mind_credit(rows, lead)
        if not vanished:
            lead = next((row for row in rows if row.lead), lead)
        usable = [row for row in rows if row.address and not self._sight(row).lost and not self._is_idled(row)]
        if not usable and any(self._sight(row).spent is not None and not self._sight(row).lost for row in rows):
            self._stand_still(rows)
            return True
        self.told_still = False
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
            lead = self._hand_over(former, usable, present, "is gone" if vanished else
                                   f"is out of credit{subs.until_words(self._sight(former).spent or 0)}"
                                   if self._sight(former).spent is not None else "is lost")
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
            self._warn_low(lead, usable)
            self._take_pulse(lead)
            self._nudge(lead, usable)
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
        if seen.spent is not None:
            # It cannot move: neither its prompt nor its silence says anything about it.
            self.sights[row.tmux] = Sight(seen.screen, seen.mark, seen.prompt, back=sight.back, spent=seen.spent,
                                          model_only=seen.model_only)
            return False
        sight.spent = None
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

    # --- credit ---------------------------------------------------------------------------------------

    def _is_idled(self, row: spawn.Spawned) -> bool:
        """Whether the member does not work for want of credit, or because somebody does its work."""
        return bool(row.relieved_by) or self._sight(row).spent is not None

    def _mind_credit(self, rows: list[spawn.Spawned], lead: spawn.Spawned) -> list[spawn.Spawned]:
        """Relieves the members that ran out of credit and wakes those that have some again; the rows as they are then."""
        # The lead first: whoever takes over from it directs the others.
        for row in sorted(rows, key=lambda row: row.tmux != lead.tmux):
            sight = self._sight(row)
            if sight.lost or sight.away or not row.address:
                continue
            if sight.spent is None:
                if row.relieved_by:
                    # It works again without this watcher: somebody typed in its terminal.
                    self._wake(row, lead)
                self.credit_due.pop(row.tmux, None)
                self.woken.pop(row.tmux, None)
                self.told_spent.discard(row.tmux)
                continue
            if self.checks < self.credit_due.get(row.tmux, 0):
                continue
            if self._has_credit_again(row, sight.spent):
                self._wake(row, lead)
                # Its next turn shows whether that is true; a message it did not take is sent again, ever later.
                self.woken[row.tmux] = self.woken.get(row.tmux, 0) + 1
                self.credit_due[row.tmux] = self.checks + WAKING_CHECKS * 2 ** self.woken[row.tmux]
                continue
            left = sight.spent - self.now()
            due = CREDIT_CHECKS if left <= 0 else min(CREDIT_CHECKS, int((left + RESET_MARGIN) // CHECK_SECONDS) + 1)
            self.credit_due[row.tmux] = self.checks + due
            if not row.relieved_by and not 0 < left <= SHORT_WAIT_SECONDS:
                lead = self._relieve(row, rows, lead)
        return sorted(swarm.members_of(self.swarm_id, spawn.load_registry()), key=lambda row: row.started)

    def _has_credit_again(self, row: spawn.Spawned, until: float) -> bool:
        """Whether the limit has started over, or its owner raised it meanwhile."""
        if until and self.now() >= until + RESET_MARGIN:
            return True
        if row.tmux not in self.credit_due:
            return False  # Refused a moment ago: a reading from before that would say otherwise.
        known = self.terminal.subscriptions(spawn_remote.split(row.tmux)[0])
        sub = next((sub for sub in known if sub.harness == row.harness), None)
        return sub is not None and sub.for_model(row.model).state in (subs.OK, subs.LOW)

    def _relieve(self, row: spawn.Spawned, rows: list[spawn.Spawned], lead: spawn.Spawned) -> spawn.Spawned:
        """Has another agent take over from `row`; the lead afterwards."""
        sight, was_lead = self._sight(row), row.tmux == lead.tmux
        backups = relief.default_backups(rows) if self.backups is None else self.backups
        ended = f"{self._name(row)} ran out of credit{subs.until_words(sight.spent or 0, self.now())}"
        try:
            heir = self.terminal.relieve(row, relief.Facts(self.swarm_id, was_lead, lead.by), backups, self.mode,
                                         sight.spent or 0.0, sight.model_only)
        except (remote.Unreachable, RuntimeError, OSError) as error:
            logger.warning("swarm %s: %s was not relieved: %s", self.swarm_id, row.tmux, error)
            if row.tmux not in self.told_spent:
                self.told_spent.add(row.tmux)
                self.credit_news.append(f"- {ended}, and nobody took over: {error}. It is woken when its credit is back: hand "
                                        "over what cannot wait.")
            return lead
        row.relieved_by = heir.address
        news = (f"{ended}. {self._name(heir)} ({swarm.Member(heir.harness, heir.model).kind}) took over its work and gets its "
                "messages")
        if not was_lead:
            self.credit_news.append(f"- {news}: replace nobody.")
            return lead
        swarm.make_lead(self.swarm_id, heir.tmux)
        heir.lead, row.lead = True, False
        for member in rows:
            if member.tmux != row.tmux and member.address and not self._is_idled(member) and not self._sight(member).away:
                self._tell(member.address, f"Swarm {self.swarm_id}: the lead {news}. It leads from now on, with the whole role: "
                           "staffing, direction, and the final report to the task initiator.")
        return heir

    def _wake(self, row: spawn.Spawned, lead: spawn.Spawned) -> None:
        """Tells a member that its credit is back; one that was relieved gets its own messages again first."""
        if self._sight(row).prompt:
            self.terminal.refuse(row)
        what = "carry on with your task where it stopped. A command you waited for may have ended meanwhile."
        if row.relieved_by:
            if not self.terminal.reinstate(row):
                return
            what = (f"{row.relieved_by} took over your work when it ran out and goes on with it, so leave that work and its files "
                    "alone. You are free for other work: tell the lead so.")
            row.relieved_by = ""
        role = "You lead" if row.tmux == lead.tmux else f"The lead is {self._name(lead)}"
        self._tell(row.address, f"Swarm {self.swarm_id}: your subscription has credit again: {what} {role}.")

    def _stand_still(self, rows: list[spawn.Spawned]) -> None:
        """Tells the person, once, that no subscription is left to work on."""
        if self.told_still:
            return
        self.told_still = True
        known = [until for row in rows if (until := self._sight(row).spent or 0) > self.now()]
        self._tell(router.USER, f"Swarm {self.swarm_id} stands still: every subscription it can use is out of credit. It goes on by "
                   "itself " + (f"at {subs.clock(min(known), self.now())}" if known else "once one has credit again")
                   + "; until then only a raised limit or a login to another harness helps.")

    def _warn_low(self, lead: spawn.Spawned, usable: list[spawn.Spawned]) -> None:
        """Tells the lead once when a subscription its members run on is about to run out, and what else is left."""
        if self.checks % CREDIT_CHECKS != 1:
            return
        for node in sorted({spawn_remote.split(row.tmux)[0] for row in usable if not self._sight(row).away}):
            known = self.terminal.subscriptions(node)
            for sub in known:
                there = [self._name(row) for row in usable if row.harness == sub.harness and spawn_remote.split(row.tmux)[0] == node]
                key = (node, sub.harness, *sorted(int(window.resets) for window in sub.windows))
                if sub.state != subs.LOW or not there or key in self.told_low:
                    continue
                self.told_low.add(key)
                spare = [subs.describe(other, self.now()) for other in known if other.state == subs.OK]
                self._tell(lead.address, f"Swarm {self.swarm_id}: a subscription is about to run out"
                           + (f" on {node}" if node else "") + f". {subs.describe(sub, self.now())}. On it: {', '.join(there)}. "
                           "Somebody on another subscription takes over from each once it is empty; that costs a handover, so give "
                           f"new work to the others now. What is left: {'; '.join(spare) or 'nothing else'}.")

    def _take_pulse(self, lead: spawn.Spawned) -> None:
        """Tells the lead, once per incident, where the swarm's discussion no longer brings it forward."""
        if self.checks % PULSE_CHECKS:
            return
        try:
            alerts = pulse.alerts(pulse.state(self.terminal.posts(self.swarm_id), self.now()))
        except board.BoardError as error:
            logger.info("the board of %s cannot be read: %s", self.swarm_id, error)
            return
        # A search that found something again can run dry again.
        self.told_pulse -= {"dry"} - alerts.keys()
        if fresh := [line for key, line in alerts.items() if key not in self.told_pulse]:
            self._tell(lead.address, f"Swarm {self.swarm_id}: its board says that work goes in circles.\n" + "\n".join(fresh)
                       + f"\n`one-conv board state {swarm.topic(self.swarm_id)}` shows where everything stands.")
            self.told_pulse |= alerts.keys()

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
                 "give the work to someone, or fire it." for row in rows
                 if row.tmux in self.refused_unreported and row.tmux != lead.tmux]
        if lead.tmux in self.refused_unreported:
            lines.insert(0, "- You sat on a prompt nobody answers. It was refused, so your turn stopped: carry on another "
                            "way, with the one-conv tools instead of shell commands, or give that step to a member "
                            "whose tool does not ask.")
        lines += self.credit_news
        self.refused_unreported, self.credit_news = [], []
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


def start(swarm_id: str, mode: str, backups: tuple[str, ...] = ()) -> None:
    """Runs the watcher in its own tmux session, which ends with the swarm."""
    spawn.start_detached(session_name(swarm_id), [str(LAUNCHER), "live", "swarm-watch", swarm_id, "--mode", mode,
                                                  *(part for spec in backups for part in ("--backup", spec))],
                         prompts.GLANCES)


def run(swarm_id: str, mode: str, backups: list[swarm.Member] | None = None, sleep: Callable[[float], None] = time.sleep,
        refuser: prompts.Refuser | None = None) -> None:
    watch, refuser = Watch(swarm_id, mode, backups=backups), refuser or prompts.Refuser()
    while watch.check():
        for _ in range(round(CHECK_SECONDS / prompts.GLANCE_SECONDS)):
            sleep(prompts.GLANCE_SECONDS)
            try:
                refuser.glance(lambda row: row.swarm == swarm_id)
            except (OSError, RuntimeError) as error:
                logger.warning("swarm %s: could not look for open questions: %s", swarm_id, error)
