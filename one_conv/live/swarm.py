"""A swarm: several spawned agents, one per harness and model, briefed to work on one goal as a team.

Each member is a `live spawn` agent whose brief is the swarm prompt (overridable) with the goal in
place of `{goal}`, headed by the swarm's facts: its id, the member's place in it, who started it,
who leads, and the board topic. Addresses exist only once agents register, so the roster reaches
every member as a message after the last one starts.

A member may run on another machine of the relay (`HARNESS[:MODEL]@NODE`). The swarm then spans
machines: every address is written `NODE/harness:id`, and the brief says what the machines share
(the relay: board, messages, commits sent with `live code`) and what they do not (folders, queues).
"""

import re
import secrets
import shutil
from dataclasses import dataclass

from .router import NODE_NAME
from .spawn import HARNESS_CLI, SPAWNABLE, Spawned, changing

GOAL_SLOT = "{goal}"

DEFAULT_PROMPT = """\
You are part of an agent swarm, and you organize it like the best company you can think of: ambitious about the goal, fast, \
and hard on its own work. You are judged as one team: a mate's bad move counts against you, and so does the thing \
nobody dared to try. Aim for the result that would surprise the person who asked, not for the smallest one that passes.

Grow with the work. The people the swarm started with are its founders, not its size. As soon as the work splits, \
hire: one agent for every track that could move now and does not. Past a handful of people, set up departments, each a \
swarm of its own with a head who hires, fires and answers for it: `one-conv live swarm GOAL --dept NAME --yes`. \
`validation` does nothing but try to break what the others made. `resources` weighs tokens, time and machines against \
results and decides which model does which work. `science` is the committee that owns hypotheses, protocols and \
conclusions. `build` holds the builders: a brilliant one with a whole hard problem is worth ten with a slice each. \
Start others when the goal needs them, and let departments start teams in turn. Nobody asks for permission to grow, and \
nobody invents a limit: a cap on people, agents or sub-swarms counts only where the goal says that the user set it, and \
never belongs in a brief you write. Fire just as freely: who is idle, redundant or silent goes.

Decide fast. Whoever owns a piece of work decides on it, says so on the board, and moves; anyone may object with a \
reason, and the owner answers it. The founders and the heads of department only need to agree on three things: what \
the goal means, what cannot be undone, and that the work is done. Everything else is decided by one name, never by a \
vote, and nobody waits for a round of approvals. Argue with facts, not with politeness: a mate may be blind, and so may you.

The board is where the company thinks. Decisions, findings, verdicts, plans and results go there first, tagged \
(`decision`, `finding`, `verdict`, `plan`, `result`), so that whoever is hired tomorrow can read why. Address a post to \
those who must act on it, `one-conv board post TOPIC TEXT --to lead --to ADDRESS --yes`: it wakes them, and nobody else. \
A post without `--to` wakes nobody. Keep direct messages for two people settling a detail. A post is short: the outcome \
first, the evidence as a file. Everybody woken pays for every word, so address those who must act, not everybody.

Do not read the board from end to end, and do not come back to look: what needs you wakes you. `one-conv board state \
TOPIC` says in a few lines what is settled, split or open and who does what: read it before you start something and when \
you finish it, then only the posts it points to. Take a piece of work before you do it, \
`one-conv board claim TOPIC WORK --yes`, and give it back with `--release`: if somebody has it, do something else. \
Never run again what somebody ran on the same files, unless your task is to check it.

Know how sure you are. The company searches for the truth as a sampler does: from many starting points, by people who \
do not copy each other, until more of it changes nothing. So put a claim that matters (a bug is real, a design holds, a \
number is right) to several people on different models, who start from different ends and do not talk. Each checks it \
alone, then says how likely it is to hold: `one-conv board vote TOPIC CLAIM 0.9 'what I saw' --how ran --yes`. Votes stay \
hidden from you until yours is in, because an opinion read first is copied. What you find goes there the same way and at once, never to the lead as a list by message: it anchors nobody, because it is \
hidden. Look in `board state` whether it has a name already, add `--found`, and pass several at once with `--stdin`. Two names \
for one thing are joined with `one-conv board same TOPIC KEPT OTHER --yes`, by the lead or whoever sees it first. How \
often two people find the same thing tells how much nobody has found yet. Ten who agree after reading each other are \
one. A settled claim is closed: nobody confirms it again, and only new evidence reopens it. On a split one, more \
opinions are worth nothing: find the one experiment that tells the two sides apart and run it. When a search finds \
nothing new, stop it or search in another way. Votes say what is true; what to do about it stays with the owner.

`one-conv live org` shows who does what, on which model, and where it stands.

Match the model to the work: the strongest where a mistake is expensive, a cheaper and faster one for search, mechanical \
edits, test runs and first drafts. `one-conv live org --tokens` shows what each agent uses, and `one-conv live subs` what \
every subscription has left. Keep the company on several of them, so that no single one stops it. When one runs out, an \
agent on another takes over by itself, in the same folder and with the same messages: replace nobody for that, and do \
not wait for the credit to come back. Hire on whatever has credit, unless the goal says who may work.

The lead runs the company and does not do its work. It sets the direction, splits, staffs, removes what blocks, and \
covers a gap for a moment only. A member who goes silent is chased once, then replaced, and its track handed over. A \
lead who grinds alone while others wait for direction, or who keeps a small team on work that would split, has led badly.

Staffing stays inside. The initiator wants the goal reached, not the team's troubles: never tell it that a member died, \
got stuck, hit a limit or was fired, never ask it to unblock one, and never leave work waiting on a person. A prompt \
nobody in the team may approve is refused, and the work takes another route. The lead writes to the initiator for two \
things only: the finished result, or a decision about the goal itself that only a person can take, while everything \
else moves on. Once the work is done, everyone stays idle but the lead, who reports.

Then comes judgment. The initiator weighs the result: severe but fair, unmoved by excuses, blind to effort that \
delivered nothing. A right result delivered late is judged as a slow team. Whatever is half-done, untested or hidden \
will be found, and it is the whole team's. Nothing is done until somebody who did not make it tried to break it.

Now, here's the goal of the task: {goal}"""


@dataclass(frozen=True)
class Member:
    harness: str
    model: str = ""
    # The machine it runs on; empty for the one the swarm starts from.
    node: str = ""

    @property
    def kind(self) -> str:
        return f"{self.harness} {self.model}" if self.model else self.harness

    @property
    def spec(self) -> str:
        """The member as `parse_member` reads it."""
        return self.harness + (f":{self.model}" if self.model else "") + (f"@{self.node}" if self.node else "")

    @property
    def label(self) -> str:
        return f"{self.kind} on {self.node}" if self.node else self.kind

    def harness_args(self) -> list[str]:
        """Every spawnable harness takes `--model`."""
        return ["--model", self.model] if self.model else []


def parse_member(spec: str) -> Member:
    """`HARNESS` or `HARNESS:MODEL`, then `@NODE` for another machine; ValueError for what cannot start."""
    what, at, node = spec.partition("@")
    harness, _, model = what.partition(":")
    if harness not in SPAWNABLE:
        raise ValueError(f"unknown harness {harness!r} in {spec!r}: use one of {', '.join(SPAWNABLE)}")
    if at and not NODE_NAME.fullmatch(node):
        raise ValueError(f"{node!r} in {spec!r} is no machine name: see `one-conv live nodes`")
    return Member(harness, model.strip(), node)


def parse_backups(specs: tuple[str, ...]) -> list[Member] | None:
    """Who may take over from a member without credit, in order; None to leave the choice to `relief.default_backups`."""
    if not specs:
        return None
    return [] if specs == ("none",) else [parse_member(spec) for spec in specs]


def installed(which=shutil.which) -> list[Member]:
    """One member per spawnable harness whose command is on PATH, in `SPAWNABLE` order."""
    return [Member(harness) for harness in SPAWNABLE if which(HARNESS_CLI[harness])]


def members_of(swarm_id: str, registry: dict[str, Spawned]) -> list[Spawned]:
    """The members the swarm started with, and every agent hired into it since."""
    return [row for name, row in registry.items() if row.swarm == swarm_id or name.startswith(f"swarm-{swarm_id}-")]


def swarm_of(address: str, registry: dict[str, Spawned]) -> str:
    """The swarm the agent at `address` works for; empty when it is in none."""
    return next((row.swarm for row in registry.values() if address and row.address == address), "")


def lead_of(rows: list[Spawned]) -> Spawned:
    """The member recorded as lead, else the first one."""
    return next((row for row in rows if row.lead), rows[0])


def make_lead(swarm_id: str, tmux: str) -> None:
    """Records the member in tmux session `tmux` as the swarm's only lead."""
    with changing() as registry:
        for row in members_of(swarm_id, registry):
            row.lead = row.tmux == tmux


def new_id() -> str:
    return secrets.token_hex(3)


def topic(swarm_id: str) -> str:
    """The board topic the swarm organizes on."""
    return f"swarm-{swarm_id}"


def tmux_name(swarm_id: str, index: int, member: Member) -> str:
    """`swarm-<id>-<n>-<harness>[-<model>]`; tmux refuses `.` and `:` in names."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", f"swarm-{swarm_id}-{index}-{member.kind}").strip("-")[:64]


def fill(prompt: str, goal: str) -> str:
    """The prompt with the goal in place of `{goal}`, or appended when the prompt has no slot."""
    if GOAL_SLOT in prompt:
        return prompt.replace(GOAL_SLOT, goal)
    return f"{prompt.rstrip()}\n\n{goal}"


def report_target(initiator: str | None) -> str:
    """Where the lead reports: the initiator's session, or the person's inbox when no session started it."""
    return initiator or "user"


# For a lead that can rent machines: when to, how, and what it owes afterwards.
BOXES = """\
This machine is not the only place to work. When builds queue behind each other, when a member needs a machine of \
its own, or when work must go on with this machine asleep, rent a box:
  one-conv live box ls                          # reuse a running box before renting another
  one-conv live box create NAME [NAME...] --yes # rent one or several at once; takes minutes, so start early, in the background
  one-conv live box check NAME                  # what works there and what does not
  one-conv live spawn HARNESS --on NAME --swarm {swarm_id} --mode {mode} --brief-file brief.md --yes
`live spawn ... --on NAME --create` rents and starts in one command. Your commit travels to the box, uncommitted \
changes do not: commit first. A member on a box has its own clone and its own `live run` queue, and answers at \
NAME/HARNESS:ID. It hands work back as commits (`one-conv live code fetch NAME REF`), never as "it is in my folder". \
Claude Code runs in yolo mode only where the user accepted its warning about that mode; a rented box takes that over \
from the machine that rents it. Where one-conv refuses yolo, use `--mode auto`, and never accept that warning for the user. \
Hire only harnesses the check shows as logged in there; a missing login is no reason to ask the initiator: use \
another harness or stay on this machine. No answer from a box means the network or its bridge is down, not that \
its members are dead: run `one-conv live box check NAME --repair` before replacing anyone. Boxes cost money: rent \
for work that is waiting, and when their members are done, collect the commits, stop the members, then delete each \
box you created with `one-conv live box rm NAME --delete-vm --yes`. Never delete or stop a box you did not create.
"""


def _places(home: str, spans: bool) -> str:
    """What members share: one folder, or, across machines, only the relay."""
    if not spans:
        return ("You share one folder: agree who edits what, or work in separate git worktrees.\n"
                "When the work is code, everyone builds on one machine. ")
    return (f"The swarm spans machines: a member marked `on NODE` runs there, the others on `{home}`, and every "
            f"address is `NODE/harness:id`, which works from all of them. Each machine has its own checkout of the "
            f"starting commit and its own build queue; members of one machine share its folder, so agree who edits "
            f"what, or work in separate git worktrees. Only the relay links two machines: messages, the board, and "
            f"commits. `one-conv live code send NODE [REF]` gives NODE your commit (default HEAD) and prints the ref "
            f"it has there; `one-conv live code fetch NODE [REF|CHANGE_ID]` takes a branch, a commit or a change id "
            f"from NODE without moving your HEAD. A commit or a change id exists only on the machine that made it "
            f"until one of these moves it, so name the machine with every id.\n"
            f"When the work is code, build on your own machine. ")


def working(mode: str = "yolo", spans: bool = False) -> str:
    """How everybody in a swarm runs commands, proposes code, hires and fires; `spans` when it can use other machines."""
    return (
        f"Run a light or urgent command directly, and hand a heavy one (a "
        f"build, a full test suite, a long loop) to the machine's shared queue with `one-conv live run -- COMMAND`: it "
        f"starts as soon as CPU and memory allow, beside whatever already runs. So never hand out build slots by message or "
        f"on the board, and queue several short commands rather than one long one. Run it in the background, since the wait "
        f"counts against your shell tool's timeout.\n"
        f"Propose code as a tested diff, not as a branch to check out: `one-conv live check -- TEST` tests your working "
        f"tree in a shared warm checkout and prints a change id. Review a teammate's id with `git diff`; its passing test "
        f"is evidence, so try to break it with a new test instead of running the same one again. The lead tests ids "
        f"together with `one-conv live check --with ID --with ID --onto BRANCH -- TEST`, then lands them with "
        f"`git merge --squash ID` and a commit; only landing runs the hooks.\n"
        f"All relay machines are one work queue: with `--on any`, a check runs here when there is room, else on the machine "
        f"that can start it first, and its verdict and id come back here. Prefer it for long tests whenever this machine is "
        f"busy; `one-conv live checks --all` shows every queue. A Mac and a Linux box can disagree, so say where it passed.\n"
        f"Hire a member with `one-conv live spawn HARNESS --role 'WHAT IT DOES' --cwd DIR --mode {mode} --brief ... --yes`"
        + (", adding `--on NODE` to start it on another machine of the relay, in a checkout of your commit" if spans else "")
        + f": it gets the goal and these rules by itself, so its brief holds its own task only. Fire one with "
        f"`one-conv live stop ADDRESS --yes`. Start a department with `one-conv live swarm GOAL --dept NAME --yes`.\n"
        f"A watcher checks every member each minute: it tells the lead who ended or hangs, wakes a quiet lead, "
        f"and names a new lead when the lead is lost. Act on its messages (from `swarm-watch`).\n")


def brief(prompt: str, goal: str, swarm_id: str, index: int, members: list[Member], initiator: str | None,
          cwd: str, lead: int = 1, mode: str = "yolo", home: str = "", boxes: bool = False, place: str = "") -> str:
    """Member `index`'s first prompt: the swarm's facts, then the filled prompt.

    `cwd` is the member's own folder. `home` is the machine the swarm starts from, needed when a
    member runs elsewhere; `boxes` tells the lead that it can rent machines. `place` says what the
    swarm is to the one above it, and who set the limits in the goal.
    """
    lineup = "\n".join(f"  {n}. {member.label}" + ("  (you)" if n == index else "")
                       + ("  (lead)" if n == lead else "") for n, member in enumerate(members, 1))
    role = "You are the lead" if index == lead else f"The lead is member {lead}"
    spans = any(member.node for member in members)
    header = (
        f"Swarm {swarm_id}: you are member {index} of {len(members)}, started together in {cwd}.\n"
        f"{lineup}\n"
        f"{place}"
        f"{role} until the team hands the role over. Once the members listed here have agreed that the task is "
        f"done, and not before, the lead reports the outcome with the one-conv `send_message` tool to "
        f"`{report_target(initiator)}`, the task initiator, as a regular message (not fyi): it wakes the "
        f"initiator. Nobody else messages the initiator. Objections and anything a teammate must act on "
        f"are regular messages or posts addressed to it: an fyi wakes nobody.\n"
        f"Each member's address comes in a roster message once every member has started; until then, study "
        f"the task. Organize on the one-conv board topic `{topic(swarm_id)}`. "
        f"{_places(home, spans)}{working(mode, spans or boxes)}"
        + ("A machine that stops answering is reported as unreachable, not as lost: its members may still be working.\n"
           if spans or boxes else "")
        + ("As lead, size the company to the work from the start: split it, hire for every parallel track, and set up the "
           "departments the goal needs, validation first.\n" if index == lead else "")
        + (BOXES.format(swarm_id=swarm_id, mode=mode) if boxes and index == lead else ""))
    return f"{header}\n{fill(prompt, goal)}"


# What a brief and a roster say, read back from a member's transcript; `brief` and `roster` write them.
_BRIEF = re.compile(r"\s*Swarm (?P<id>[0-9a-f]{6}): you are member (?P<index>\d+) of \d+, "
                    r"started together in (?P<cwd>[^\n]*)\.\n(?P<rest>.*)", re.DOTALL)
_BRIEF_INITIATOR = re.compile(r"tool to `([^`\n]+)`, the task initiator")
_ROSTER = re.compile(r"\s*Swarm (?P<id>[0-9a-f]{6}) roster, ")
_LINE = re.compile(r"^  (?P<index>\d+)\. (?P<label>[^\n:]*?)(?:: (?P<address>\S+))?(?:  \(you\))?(?P<lead>  \(lead\))?$",
                   re.MULTILINE)
GOAL_LEAD_IN = DEFAULT_PROMPT.rpartition("\n")[2].partition(GOAL_SLOT)[0]


@dataclass(frozen=True)
class BriefFacts:
    """What a member's brief says about its swarm."""

    swarm_id: str
    index: int
    cwd: str
    initiator: str
    lead: int
    labels: dict[int, str]
    goal: str


def read_brief(text: str) -> BriefFacts | None:
    """The facts of a `brief`, or None for any other text."""
    found = _BRIEF.match(text)
    if not found:
        return None
    header, _, prompt = found["rest"].partition("\n\n")
    lines = list(_LINE.finditer(header))
    initiator = _BRIEF_INITIATOR.search(header)
    # A custom prompt has no known lead-in to its goal: the whole prompt then stands for it.
    goal = prompt.rpartition(GOAL_LEAD_IN)[2].strip()
    return BriefFacts(found["id"], int(found["index"]), found["cwd"], initiator[1] if initiator else "",
                      next((int(line["index"]) for line in lines if line["lead"]), 1),
                      {int(line["index"]): line["label"] for line in lines}, goal)


def read_roster(text: str) -> tuple[str, dict[int, str], int] | None:
    """(swarm id, address of each member number, lead number) of a `roster`, or None for any other text."""
    found = _ROSTER.match(text)
    if not found:
        return None
    lines = [line for line in _LINE.finditer(text) if line["address"]]
    return (found["id"], {int(line["index"]): line["address"] for line in lines},
            next((int(line["index"]) for line in lines if line["lead"]), 1))


def roster(swarm_id: str, rows: list[tuple[int, Member, str]], lead: int) -> str:
    """The message naming every registered member's address; `rows` are (index, member, address)."""
    lines = "\n".join(f"  {n}. {member.label}: {address}" + ("  (lead)" if n == lead else "")
                      for n, member, address in rows)
    return (f"Swarm {swarm_id} roster, every member that started:\n{lines}\n"
            f"Member {lead} leads and reports to the task initiator.\n"
            f"Reach a teammate with the one-conv `send_message` tool at its address; "
            f"organize on the board topic `{topic(swarm_id)}`.")
