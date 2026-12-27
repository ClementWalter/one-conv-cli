"""What a swarm was started to do and under which rules, for everybody who joins it later.

The members a swarm starts with read it in their briefs. An agent hired afterwards, maybe on another machine, would
only know the task it is hired for: `live spawn` puts the charter in front of that. The charter is kept
in a file of the machine that starts the swarm and as a post tagged `charter` on the swarm's board topic, where the
other machines find it.

A department is a swarm that a member starts for one function of the team. Its charter names the swarm above it.
"""

import json
import logging
import re
from dataclasses import asdict, dataclass, fields

from . import swarm
from .model import live_home

logger = logging.getLogger(__name__)

TAG = "charter"
# Bytes of the goal and of the user's own prompt that the post holds, of the 32 KB of a board post.
GOAL_BYTES, PROMPT_BYTES = 18_000, 8_000
# A department's name, as the board and the command line take it.
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_JSON = re.compile(r"```json\n(.*)\n```", re.DOTALL)

# What each department is for. A team can start one under any other name: its goal then says it all.
DEPARTMENTS = {
    "validation": """\
You validate, and you build nothing. Try to break every change and every claim before the company relies on it: a new \
test rather than the author's again, hostile inputs, a real end-to-end run, the numbers of a report recomputed from the \
raw data. Give each a verdict on the parent's board topic, tagged `verdict`: accepted, or refused with the case that \
fails. Nothing is called done without one. You answer to the lead, never to the authors. A queue in front of you \
stops everybody, so hire when it grows, and check first what most depends on.""",
    "resources": """\
You get the most result out of every token, hour and euro. Watch `one-conv live org SWARM --tokens` for who uses what and \
`one-conv live subs --all` for what is left. Put the strongest model where a mistake is expensive or the problem is hard \
(design, proof, a bug nobody finds), and a cheaper, faster one on the rest (search, mechanical edits, test runs, first \
drafts), and say which model does which kind of work. Move work before a subscription runs out. Find idle agents, \
work done twice, subjects that many discuss and nobody settles (`one-conv board state`), and machines that wait while others queue; rent, share out and return machines. Post each allocation \
with its numbers, tagged `resources`. Growth is not waste: an extra agent that shortens the critical path pays. The \
only spending limits are those the user set.""",
    "science": """\
You are the scientific committee: you own what the company holds to be true. Before an experiment, write down the \
hypothesis, the baseline, the metric, and the result that would prove the idea wrong. After it, look for leaks, \
luck, cherry-picking and a simpler explanation, and have what matters replicated by somebody who did not run it. Read \
the literature. Have the claims that matter voted on blind (`one-conv board vote`), by people on different models, and \
watch `one-conv board state`: give each split claim the experiment that decides it, and call a dry search over. Kill the lines that failed, by name, and propose bolder ones than the team would dare. Post on the \
parent's board topic, tagged `finding` or `verdict`.""",
    "build": """\
You ship. Each builder owns a whole problem, from the design to the proof that it works, and nobody owns half of one. \
The hardest problem goes to the strongest builder on the strongest model, undisturbed; what can be done in parallel gets \
one builder each. Cut the work so that nobody waits for anybody: agree on the interface first, then build both sides. \
Propose tested diffs, small enough to be judged in minutes, and hand each to validation as soon as it passes.""",
}


@dataclass(frozen=True)
class Charter:
    id: str
    goal: str
    mode: str = "yolo"
    initiator: str = ""
    # A prompt of the user's own; empty for the usual one, which each version of one-conv words itself.
    prompt: str = ""
    department: str = ""
    parent: str = ""
    # Whether the limits on people in the goal are the user's: agents invent some that nobody asked for.
    user_limits: bool = False

    @property
    def rules(self) -> str:
        return swarm.fill(self.prompt or swarm.DEFAULT_PROMPT, self.goal)


def from_json(data: dict) -> Charter:
    known = {item.name for item in fields(Charter)}
    return Charter(**{key: value for key, value in data.items() if key in known})


def _path(swarm_id: str):
    return live_home() / "swarms" / f"{swarm_id}.json"


def save(charter: Charter) -> None:
    path = _path(charter.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps(asdict(charter), indent=1))
    partial.replace(path)


def _cut(text: str, size: int) -> str:
    return text.encode()[:size].decode(errors="ignore")


def publish(charter: Charter, session, origin: str) -> None:
    """Post the charter where the other machines and the person read it; without a relay there are none."""
    from .. import board
    data = {**asdict(charter), "goal": _cut(charter.goal, GOAL_BYTES), "prompt": _cut(charter.prompt, PROMPT_BYTES)}
    text = (f"Charter of {_kind(charter)}: its goal, and what everybody hired into it is told.\n\n"
            f"```json\n{json.dumps(data, ensure_ascii=False, indent=1)}\n```")
    try:
        author, name = board.author_for(session, origin)
        board.post(board.plan(swarm.topic(charter.id), text, [TAG]), author, name, board.reader_for(None, session))
    except board.BoardError as error:
        logger.info("the charter of swarm %s stays on this machine: %s", charter.id, error)


def load(swarm_id: str) -> Charter | None:
    """The charter of a swarm, from this machine or else from the board; None for a swarm that has none."""
    from .. import board
    try:
        return from_json(json.loads(_path(swarm_id).read_text()))
    except (OSError, ValueError, TypeError):
        pass
    try:
        posts = board.read(swarm.topic(swarm_id), TAG, [TAG], 1, peek=True, show_all=True)["posts"]
        found = from_json(json.loads(_JSON.search(posts[0]["text"])[1])) if posts else None
    except (board.BoardError, ValueError, TypeError, KeyError):
        return None
    if found is None or found.id != swarm_id:
        return None
    save(found)
    return found


def _kind(charter: Charter) -> str:
    if charter.department:
        return f"swarm {charter.id}, the {charter.department} department of swarm {charter.parent}"
    return f"swarm {charter.id}"


def above(charter: Charter, parent: Charter | None) -> str:
    """The place of a department in its company, for the briefs of its members; empty for a swarm of its own."""
    if not charter.parent:
        return ""
    name = charter.department or "a team"
    mission = DEPARTMENTS.get(charter.department, "")
    goal = f" That swarm's goal, which yours serves: {_line(parent.goal)}" if parent else ""
    return (f"You are {'the ' + name + ' department' if charter.department else name} of swarm {charter.parent}. Its board topic is "
            f"`{swarm.topic(charter.parent)}`: read what concerns you there and post your results there.{goal}\n"
            + (f"Your mission: {mission}\n" if mission else ""))


def _line(text: str, chars: int = 1500) -> str:
    """A goal on one line, since a brief's header ends at its first empty one."""
    flat = " ".join(text.split())
    return flat if len(flat) <= chars else flat[:chars].rstrip() + "…"


def hire_brief(charter: Charter, by: str, role: str, task: str, spans: bool = False) -> str:
    """The first prompt of an agent hired into a swarm: who it joins, the same rules as everybody, then its own task."""
    return (
        f"You join {_kind(charter)}" + (f", as {role}" if role else "") + f", hired by {by or 'the user'}. You are a full member: its goal "
        f"is yours, and so are its rules. Do your own task, at the very end, and say so when you see the goal better "
        f"served another way.\n"
        f"`one-conv live org {charter.id}` shows who does what and who leads. Organize on the board topic "
        f"`{swarm.topic(charter.id)}`: read it before you start.\n"
        f"{above(charter, load(charter.parent) if charter.parent else None)}{limits(charter)}"
        f"{swarm.working(charter.mode, spans)}\n{charter.rules}\n\n"
        f"Your own task, from {by or 'the user'}:\n\n{task}")


# --- limits nobody asked for ----------------------------------------------------------------------

# "one browser per member" and "4 test workers" limit something else.
_PEOPLE = r"(?:(?!per\b|par\b|for\b|of\b)\w+ ){0,2}(?:members?|agents?|hires?|teammates?|people|persons?|membres?|personnes?)\b"
_NUMBER = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|twelve|un|une|deux|trois|quatre|cinq|six|sept|huit|dix)"
_LIMITS = re.compile(
    rf"(?:at most|no more than|not more than|never more than|max(?:imum)?(?: of)?|up to|limited? to|cap(?:ped)?(?: of| at)?|au plus|"
    rf"pas plus de|maximum(?: de)?|jusqu'à|limité à)\s+{_NUMBER}\s+{_PEOPLE}"
    rf"|{_NUMBER}\s+{_PEOPLE}\s+(?:at most|max(?:imum)?\b|or fewer|or less|au plus|au maximum)"
    r"|(?:team|swarm|head) ?(?:size|count) (?:is |of |stays )?(?:limited|capped|at most|max\w*|under|below)"
    r"|(?:hire|spawn|recruit) (?:nobody|no one|no more|no other)"
    r"|(?:do not|don't|never|without|must not) (?:(?:hir|recruit)\w*|(?:spawn|start)(?:ing)?(?: (?:a|an|any|your|own|other|more|new|further|"
    r"additional|nested))* ?(?:sub-?)?(?:swarms?|agents?|members?|teammates?|teams?|(?=[.,;:!]|$)))"
    r"|no (?:nested|sub-?|further|other|additional|new) ?-?(?:swarms?|hires?|agents?|members?)"
    r"|(?:n'embauche|ne recrute|pas de sous-swarm|aucun sous-swarm)\w*", re.IGNORECASE)


def limits_in(goal: str) -> list[str]:
    """What the goal says against growing: a number of people not to pass, or a ban on hiring or on sub-swarms."""
    return list(dict.fromkeys(" ".join(found[0].split()) for found in _LIMITS.finditer(goal)))


def limits(charter: Charter) -> str:
    """Who set the limits on the team's size, said so that no lead takes a guess for an order."""
    if charter.user_limits:
        return "The limits on people in the goal are the user's own words: keep them.\n"
    return "Nobody set a limit on how many you are, nor on sub-swarms.\n"
