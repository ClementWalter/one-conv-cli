"""One work queue for every machine of the relay: a check runs where there is room for it.

The machine that asks sends the change as Git objects and waits for the verdict. The machine that
runs it does what `live check` does there: its own queue, a warm checkout, its own record of what
already passed. The job is a tmux session of its own, so neither a bridge restart nor a relay cut
loses it, and asking again for the same files finds the result.
"""

import json
import os
import re
import secrets
import signal
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

from . import check, code, hubclient, nodes, remote, slots, spawn
from .model import live_home
from .service import LAUNCHER
from .snapshot import SnapshotError

ANY = "any"
ROOM_SECONDS = 25.0
# How often the asking machine looks: quickly at first, since a warm check can take seconds.
POLL_SECONDS = (2.0, 15.0)
# A machine out of reach for longer is given up on; its job goes on.
LOST_SECONDS = 600.0
ENDING = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
# The end of a log that travels back; the relay's answers hold 64 KB.
TAIL_CHARS = 48_000
JOB = re.compile(r"[a-f0-9]{12}")


# --- on the machine that runs the check -----------------------------------------------------------


def _jobs() -> Path:
    return live_home() / "check-jobs"


def _session(job: str) -> str:
    return f"check-{job}"


def _room(request: dict, sender: str) -> dict:
    argv, name = request.get("argv") or [], request.get("name") or ""
    idle, memory = slots.load()
    queue = slots.tickets()
    return {"idle": idle, "memory": memory, "lack": slots.shortage(idle, memory, slots.limits()),
            "running": sum(row.running for row in queue), "waiting": sum(not row.running for row in queue),
            "queue": [{"label": row.label[:200], "by": row.by, "queued": row.queued, "started": row.started}
                      for row in queue[:20]],
            "missing": bool(argv) and slots.missing(argv), "known": bool(name) and code._store(name).is_dir()}


def _start(request: dict, sender: str) -> dict:
    argv, commit, base = request.get("argv"), str(request.get("commit")), str(request.get("base"))
    subdir = str(request.get("subdir") or "")
    if not isinstance(argv, list) or not argv or not all(isinstance(part, str) for part in argv):
        raise remote.Refused("a check needs a command")
    if not code.SHA.fullmatch(commit) or not code.SHA.fullmatch(base):
        raise remote.Refused("invalid commit")
    if Path(subdir).is_absolute() or ".." in Path(subdir).parts:
        raise remote.Refused("invalid folder")
    if not code._store(str(request.get("name"))).is_dir():
        raise remote.Refused("send the change first")
    if slots.missing(argv):
        raise remote.Refused(f"{argv[0]} is not installed there")
    folder = _jobs()
    folder.mkdir(parents=True, exist_ok=True)
    for path in folder.iterdir():
        if path.stat().st_mtime < time.time() - check.KEEP_SECONDS:
            path.unlink(missing_ok=True)
    # The asking machine names the job, so it can stop one whose start it never heard back about.
    job = str(request.get("job"))
    if not JOB.fullmatch(job) or (folder / f"{job}.json").exists() or (folder / f"{job}.state").exists():
        raise remote.Refused("invalid, used or stopped check")
    (folder / f"{job}.json").write_text(json.dumps({
        "name": request["name"], "commit": commit, "base": base, "subdir": subdir, "argv": argv,
        "again": bool(request.get("again")), "alone": bool(request.get("alone")), "by": str(request.get("by") or sender)[:200]}))
    try:
        spawn.start_detached(_session(job), [str(LAUNCHER), "live", "check-job", job])
    except RuntimeError as error:
        raise remote.Refused(str(error)) from None
    return {}


def run_job(job: str) -> None:
    """Runs a job left by `_start`; `_status` reads the state it writes."""
    request = json.loads((_jobs() / f"{_known(job)}.json").read_text())
    try:
        repo = check.repo_in(code._store(request["name"]), request["subdir"])
        change = check.Change(request["commit"], check._tree_of(repo.root, request["commit"]), request["base"])
        check._keep(repo, change.commit)
        check.prune()
        result = check.run(repo, change, request["argv"], request["by"], request["again"], request["alone"],
                           waiting=lambda ahead, why: _write(job, {"state": "waiting", "why": f"{why}, {len(ahead)} ahead"}),
                           started=lambda: _write(job, {"state": "running"}))
        _write(job, {"state": "done", "result": vars(result), "tail": _tail(result.log)})
    except (check.CheckError, slots.SlotError, SnapshotError, OSError, remote.Refused) as error:
        _write(job, {"state": "done", "error": str(error)[:2000]})


def _write(job: str, state: dict) -> None:
    handle, partial = tempfile.mkstemp(dir=_jobs())
    with os.fdopen(handle, "w") as output:
        json.dump(state, output)
    os.replace(partial, _jobs() / f"{job}.state")


def _tail(path: str) -> str:
    try:
        text = Path(path).read_bytes()[-4 * TAIL_CHARS:].decode(errors="replace")[-TAIL_CHARS:]
    except OSError:
        return ""
    # Escapes make control characters longer in JSON than in the log.
    while len(json.dumps(text, ensure_ascii=False)) > TAIL_CHARS + 2:
        text = text[len(text) // 4 + 1:]
    return text


def _known(job: str) -> str:
    if not JOB.fullmatch(job) or not (_jobs() / f"{job}.json").is_file():
        raise remote.Refused("unknown check")
    return job


def _status(request: dict, sender: str) -> dict:
    job = _known(str(request.get("job")))
    # The session is read before the verdict: a job that ends in between has left one.
    alive = spawn.tmux_taken(_session(job))
    try:
        state = json.loads((_jobs() / f"{job}.state").read_text())
    except FileNotFoundError:
        state = {"state": "preparing"}
    return state if alive or state["state"] == "done" else {"state": "gone"}


def _stop(request: dict, sender: str) -> dict:
    job = str(request.get("job"))
    if not JOB.fullmatch(job):
        raise remote.Refused("unknown check")
    if not (_jobs() / f"{job}.json").exists():
        # Its start may still be on the way, and must find this.
        _jobs().mkdir(parents=True, exist_ok=True)
        _write(job, {"state": "gone"})
    # The hang-up reaches the job, which stops its command and leaves the queue.
    spawn._tmux("kill-session", "-t", f"={_session(job)}")
    return {}


HANDLERS = {"check-room": _room, "check-start": _start, "check-status": _status, "check-stop": _stop}


def handle(request: dict, sender: str) -> dict:
    return HANDLERS[request["kind"]](request, sender)


# --- on the machine that asks ---------------------------------------------------------------------


@dataclass(frozen=True)
class Room:
    """What one machine says about its queue."""

    node: str
    lack: str = ""
    running: int = 0
    waiting: int = 0
    # It received this repository before, so it needs little more than the change, and its build is warm.
    known: bool = False
    missing: bool = False
    idle: float | None = None
    memory: float | None = None
    queue: tuple[dict, ...] = ()

    @property
    def free(self) -> bool:
        return not self.lack and not self.waiting


def rooms(argv: list[str] | None = None, name: str = "") -> list[Room]:
    """Every other online machine that accepts checks, asked at the same time."""
    hub = hubclient.configured()
    try:
        online = [row["node"] for row in nodes.listed(hub) if row.get("online") and row["node"] != hub.node] if hub else []
    except (hubclient.HubUnavailable, hubclient.HubRefused) as error:
        raise check.CheckError(f"the relay does not list its machines: {error}") from None

    def ask(node: str) -> Room | None:
        try:
            answer = remote.call(node, "check-room", timeout=ROOM_SECONDS, argv=argv or [], name=name)
        except (remote.Unreachable, remote.Refused):
            return None
        return Room(node, **{key: answer[key] for key in ("lack", "running", "waiting", "known", "missing", "idle", "memory")
                             if key in answer}, queue=tuple(answer.get("queue") or ()))
    with ThreadPoolExecutor(max_workers=max(1, len(online))) as pool:
        return [room for room in pool.map(ask, online) if room]


def here(argv: list[str] | None = None) -> Room:
    idle, memory = slots.load()
    queue = slots.tickets()
    return Room("", slots.shortage(idle, memory, slots.limits()), sum(row.running for row in queue),
                sum(not row.running for row in queue), True, bool(argv) and slots.missing(argv))


def choose(own: Room, others: list[Room]) -> str:
    """The machine that starts the check first; "" for this one, which nothing has to travel to."""
    able = [room for room in (own, *others) if not room.missing]
    if not able or own in able and own.free:
        return ""
    free = [room for room in able if room.free]
    if free:
        return min(free, key=lambda room: (not room.known, room.running, room.node)).node
    # Nobody has room: the shortest line. An empty queue starts its first command however busy the machine is.
    return min(able, key=lambda room: (room.waiting + bool(room.running), room.node != "", not room.known, room.running, room.node)).node


def pick(repo: check.Repo, argv: list[str]) -> str:
    own = here(argv)
    return "" if own.free and not own.missing else choose(own, rooms(argv, code.name_of(repo.root)))


def run(node: str, repo: check.Repo, change: check.Change, argv: list[str], by: str, again: bool, alone: bool,
        say: Callable[[str], None], sleep: Callable[[float], None] = time.sleep) -> check.Result:
    """Tests `change` on `node` and waits for the verdict; stopping this process stops the check there."""
    previous = {number: signal.signal(number, _leave) for number in ENDING}
    job = ""
    try:
        code.send(node, repo.root, change.id, modules=True)
        job = secrets.token_hex(6)
        remote.call(node, "check-start", job=job, name=code.name_of(repo.root), commit=change.commit, base=change.base,
                    subdir=repo.subdir, argv=argv, again=again, alone=alone, by=by)
        say(f"testing on {node}")
        answer = _wait(node, job, say, sleep)
        job = ""
    except (remote.Unreachable, remote.Refused, hubclient.HubUnavailable, hubclient.HubRefused) as error:
        raise check.CheckError(f"{node}: {error}") from None
    finally:
        if job:
            with suppress(remote.Unreachable, remote.Refused, hubclient.HubUnavailable, hubclient.HubRefused):
                remote.call(node, "check-stop", timeout=20, job=job)
        for number, handler in previous.items():
            signal.signal(number, handler)
    if answer.get("error"):
        raise check.CheckError(f"{node}: {answer['error']}")
    result = replace(check.as_result(answer["result"]), node=node)
    handle, log = tempfile.mkstemp(prefix=f"{change.id}-", suffix=".log", dir=check.logs())
    with os.fdopen(handle, "w") as output:
        output.write(answer.get("tail") or "")
    result = replace(result, log=log)
    check.record(repo, argv, result)
    return result


def _leave(number: int, _frame) -> None:
    # The launcher passes a signal on that the terminal already sent: the second must not cut the cleanup short.
    for ending in ENDING:
        signal.signal(ending, signal.SIG_IGN)
    raise SystemExit(128 + number)


def _wait(node: str, job: str, say: Callable[[str], None], sleep: Callable[[float], None]) -> dict:
    pause, told, lost = POLL_SECONDS[0], "", 0.0
    while True:
        sleep(pause)
        pause = min(pause * 1.5, POLL_SECONDS[1])
        try:
            answer = remote.call(node, "check-status", timeout=30, job=job)
        except remote.Gone:
            raise
        except remote.Unreachable as error:
            lost = lost or time.monotonic()
            if time.monotonic() - lost > LOST_SECONDS:
                raise remote.Unreachable(f"no answer for {LOST_SECONDS / 60:.0f} minutes ({error}). The check goes on "
                                         "there: run the same command again to read its verdict") from None
            continue
        lost = 0.0
        if answer["state"] == "done":
            return answer
        if answer["state"] == "gone":
            raise check.CheckError(f"the check ended on {node} without a verdict: the machine restarted, or somebody stopped it.")
        word = f"waiting on {node}: {answer.get('why')}" if answer["state"] == "waiting" else ""
        if word and word != told:
            say(word)
            told = word
