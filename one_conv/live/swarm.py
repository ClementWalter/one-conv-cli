"""A swarm: several spawned agents, one per harness and model, briefed to work on one goal as a team.

Each member is a `live spawn` agent whose brief is the swarm prompt (overridable) with the goal in
place of `{goal}`, headed by the swarm's facts: its id, the member's place in it, who started it,
who leads, and the board topic. Addresses exist only once agents register, so the roster reaches
every member as a message after the last one starts.
"""

import re
import secrets
import shutil
from dataclasses import dataclass

from .spawn import SPAWNABLE

# The command each harness runs as; cursor's agent CLI is `agent`.
HARNESS_CLI = {"claude": "claude", "codex": "codex", "cursor": "agent", "omp": "omp", "agy": "agy"}

GOAL_SLOT = "{goal}"

DEFAULT_PROMPT = """\
You are part of an agent swarm. You are a team: you need to reach consensus for the team to move. \
Argue everything; don't blindly trust your mates, they may be blind themselves. You are evaluated as a \
team: their bad moves count against you. The team decides, the team builds, the team is accountable. \
If there is anything you're not comfortable with, say it loud or never.

Team members communicate with one-conv, either pushing messages directly to each other or through the \
board to organize the work. As a team member, you can spawn your own swarm (swarm-of-swarms mode): your \
job, your tools, do what you want, you don't need to tell the others. The team wants to know what you say, \
not what your swarm says: you are accountable. The team is free to organize itself, to give dedicated \
roles, and to hire new team members with one-conv. The team is done when it reaches consensus that the \
task is done. Once the team is done, everyone stays idle but the lead, who reports to the task initiator.

Speed counts as much as quality: a right result delivered late is judged as a slow team. The team size you \
started with is a guess, not a constraint. The lead owns staffing: a strong lead hires as soon as the work \
can be split and the team is too small to move fast, and fires a member who is idle, redundant or slowing \
the team down. Hiring and firing dynamically is part of the lead's quality, and the judge weighs it; a lead \
who lets a small team grind through parallel work, or keeps dead weight, has led badly. Any member who \
sees the team understaffed or overstaffed says so to the lead.

The lead orchestrates the crowd; it does not do the crowd's work. A lead may cover a gap for a moment, \
never as the plan: a member who goes silent or stalls is chased once, then replaced: fire it, hire a \
fresh member, hand over its track. A lead heads down in a teammate's job while the rest of the team \
waits for direction has led badly.

Then comes judgment. The initiator weighs the result, and the initiator is the almighty judge: severe but \
fair, unmoved by excuses, blind to effort that delivered nothing. Dura lex, sed lex. Whatever is \
half-done, untested or hidden will be found, and the blame falls on the whole team, forever. Do not \
disappoint the judge.

Now, here's the goal of the task: {goal}"""


@dataclass(frozen=True)
class Member:
    harness: str
    model: str = ""

    @property
    def label(self) -> str:
        return f"{self.harness} {self.model}" if self.model else self.harness

    def harness_args(self) -> list[str]:
        """Every spawnable harness takes `--model`."""
        return ["--model", self.model] if self.model else []


def parse_member(spec: str) -> Member:
    """`HARNESS` or `HARNESS:MODEL`; ValueError for a harness `live spawn` cannot start."""
    harness, _, model = spec.partition(":")
    if harness not in SPAWNABLE:
        raise ValueError(f"unknown harness {harness!r} in {spec!r}: use one of {', '.join(SPAWNABLE)}")
    return Member(harness, model.strip())


def installed(which=shutil.which) -> list[Member]:
    """One member per spawnable harness whose command is on PATH, in `SPAWNABLE` order."""
    return [Member(harness) for harness in SPAWNABLE if which(HARNESS_CLI[harness])]


def members_of(swarm_id: str, registry: dict) -> list:
    """The spawned rows (see spawn.Spawned) whose tmux session belongs to the swarm."""
    return [row for name, row in registry.items() if name.startswith(f"swarm-{swarm_id}-")]


def new_id() -> str:
    return secrets.token_hex(3)


def topic(swarm_id: str) -> str:
    """The board topic the swarm organizes on."""
    return f"swarm-{swarm_id}"


def tmux_name(swarm_id: str, index: int, member: Member) -> str:
    """`swarm-<id>-<n>-<harness>[-<model>]`; tmux refuses `.` and `:` in names."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", f"swarm-{swarm_id}-{index}-{member.label}").strip("-")[:64]


def fill(prompt: str, goal: str) -> str:
    """The prompt with the goal in place of `{goal}`, or appended when the prompt has no slot."""
    if GOAL_SLOT in prompt:
        return prompt.replace(GOAL_SLOT, goal)
    return f"{prompt.rstrip()}\n\n{goal}"


def report_target(initiator: str | None) -> str:
    """Where the lead reports: the initiator's session, or the person's inbox when no session started it."""
    return initiator or "user"


def brief(prompt: str, goal: str, swarm_id: str, index: int, members: list[Member], initiator: str | None,
          cwd: str, lead: int = 1) -> str:
    """Member `index`'s first prompt: the swarm's facts, then the filled prompt."""
    lineup = "\n".join(f"  {n}. {member.label}" + ("  (you)" if n == index else "")
                       + ("  (lead)" if n == lead else "") for n, member in enumerate(members, 1))
    role = "You are the lead" if index == lead else f"The lead is member {lead}"
    header = (
        f"Swarm {swarm_id}: you are member {index} of {len(members)}, started together in {cwd}.\n"
        f"{lineup}\n"
        f"{role} until the team hands the role over by consensus. Once every member has agreed the task is "
        f"done, and not before, the lead reports the outcome with the one-conv `send_message` tool to "
        f"`{report_target(initiator)}`, the task initiator, as a regular message (not fyi): it wakes the "
        f"initiator. Nobody else messages the initiator. Votes, objections and anything a teammate must act on "
        f"are regular messages too: an fyi wakes nobody.\n"
        f"Each member's address comes in a roster message once every member has started; until then, study "
        f"the task. Organize on the one-conv board topic `{topic(swarm_id)}`. You share one folder: agree "
        f"who edits what, or work in separate git worktrees.\n"
        f"Hire a member with `one-conv live spawn HARNESS --cwd DIR --brief ... --yes`; fire one with "
        f"`one-conv live stop ADDRESS --yes`; start a swarm of your own with `one-conv live swarm GOAL --yes`.\n"
        + (f"As lead, size the team to the work from the start: split it, hire for every parallel track, "
           f"fire whoever no longer pulls their weight, and replace a silent member rather than doing its work.\n" if index == lead else ""))
    return f"{header}\n{fill(prompt, goal)}"


def roster(swarm_id: str, rows: list[tuple[int, Member, str]], lead: int) -> str:
    """The message naming every registered member's address; `rows` are (index, member, address)."""
    lines = "\n".join(f"  {n}. {member.label}: {address}" + ("  (lead)" if n == lead else "")
                      for n, member, address in rows)
    return (f"Swarm {swarm_id} roster, every member that started:\n{lines}\n"
            f"Member {lead} leads and reports to the task initiator.\n"
            f"Reach a teammate with the one-conv `send_message` tool at its address; "
            f"organize on the board topic `{topic(swarm_id)}`.")
