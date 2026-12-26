"""`live box check NODE`: observe that a box works from end to end, name what does not, and repair it on request.

The caller drives every step through the box's own bridge (box_probe.py answers there). A row is `ok` only
when its effect was seen: a message counts once its answer came back, because a session without a login is
listed and accepts messages all the same. A stub session first proves the transport, then one real agent
per harness proves its login.

Verdicts: `ready` when every row was observed, `failed` when one was not, and `unproven` when nothing failed
and only the exchange with another box is missing, because no other box answers.

Killing the bridge leaves agents running and the relay keeps their messages. A reboot ends every agent, so
the VM is restarted only when no agent, tmux session or terminal login is on it but this check's. Both are observed once and kept on the
box as a dated proof. Both hold for one service unit and one boot; the kill, which can be repeated while
agents work, also shows that the code starts, so new code voids it.
"""

import logging
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from .. import pack
from . import box, box_create, box_probe, box_setup, claude, hubclient, router, stub
# The bridge hands `box-check` requests to this module's on_box.
from .box_probe import KILL_ROW, PEER_ROW, REBOOT_ROW, CheckError
from .box_probe import on_box as on_box

logger = logging.getLogger(__name__)

OK, FAILED, MISSING = "ok", "failed", "not observed"
READY, UNPROVEN = "ready", "unproven"
EXIT = {READY: 0, FAILED: 1, UNPROVEN: 3}
NOT_SETUP = "not set up"
NONBLOCKING = (OK, NOT_SETUP, "info")
# What each proof holds for.
BOUND_TO = {PEER_ROW: ("code", "unit"), KILL_ROW: ("code", "unit", "boot"), REBOOT_ROW: ("unit", "boot")}
# A bridge that starts later than this after boot did not come back by itself.
BOOT_SECONDS = 180.0
RETURN_SECONDS = 300.0
ANSWER_SECONDS = 60.0
AGENT_SECONDS = 150.0
# The archive syncs every minute.
ARCHIVE_SECONDS = 150.0


@dataclass
class Row:
    name: str
    state: str
    detail: str = ""
    fix: str = ""
    seconds: float = 0.0
    warning: str = ""

    def __post_init__(self):
        self.detail = pack.redact(self.detail)[0]
        self.fix = pack.redact(self.fix)[0]


def verdict(rows: list[Row]) -> str:
    missing = [row for row in rows if row.state not in NONBLOCKING]
    if not missing:
        return READY
    return UNPROVEN if all(row.name == PEER_ROW and row.state == MISSING for row in missing) else FAILED


def new_word() -> str:
    return uuid.uuid4().hex[:12]


# --- what the box's facts say -------------------------------------------------------------------------

def bridge_row(facts: dict, node: str) -> Row:
    found = facts["bridge"]
    wrong = [text for bad, text in (
        (found["node"] != node, f"it runs as node {found['node']}"),
        (not found["service"], "it does not run from the login service, so nothing restarts it"),
        (not found["linger"], "lingering is off, so it does not start before someone logs in"),
        (found["code_changed"] > found["started"], "it runs older one-conv code than the box holds"),
    ) if bad]
    return Row("bridge", FAILED if wrong else OK, "; ".join(wrong) or f"node {node}", "--repair" if wrong else "")


def version_row(facts: dict, digest: str) -> Row:
    same = facts["bridge"]["code"] == digest
    return Row("one-conv version", OK if same else FAILED,
               digest if same else f"the box runs {facts['bridge']['code']}, this machine {digest}", "" if same else "--repair")


def _major(version: str) -> int:
    digits = version.lstrip("v").split(".")[0]
    return int(digits) if digits.isdigit() else 0


def tools_row(facts: dict) -> Row:
    found = facts["tools"]
    wrong = [f"{tool} is missing or does not run" for tool in box_probe.TOOLS if not found.get(tool)]
    if found.get("node") and _major(found["node"]) < box_setup.NODE_MAJOR:
        wrong.append(f"node {found['node']} is older than {box_setup.NODE_MAJOR}")
    versions = ", ".join(version if tool in version.lower() else f"{tool} {version}" for tool, version in found.items() if version)
    return Row("tools", FAILED if wrong else OK, "; ".join(wrong) or versions, "--repair" if wrong else "")


def login_failure(node: str, harness: str, references: dict[str, str], detail: str) -> Row:
    """Name the configured fields locally. A broker keeps its references on the renting machine."""
    _, login, keys = box_create.LOGINS[harness]
    renew = {
        "CLAUDE_CODE_OAUTH_TOKEN": "run `claude setup-token` in your own terminal",
        "ANTHROPIC_API_KEY": "create a new API key in the Claude Console",
        "CURSOR_API_KEY": "create an API key in the Cursor dashboard",
        "CODEX_ACCESS_TOKEN": "create a Codex access token in ChatGPT Admin > Access tokens",
    }
    fixes = []
    for key in keys:
        if key in references:
            field = references[key] or "its 1Password field on the broker"
            fixes.append(f"{key}: {renew[key]}, then update {field}")
    if not fixes:
        return Row(f"{harness} login", FAILED, detail, f"on the box: {login}")
    where = "On the broker, run" if any(references.get(key) == "" for key in keys) else "Run"
    fixes.append(f"{where} `one-conv live box start {node} --yes` and restart any agents using the old token")
    return Row(f"{harness} login", FAILED, detail, ". ".join(fixes))


def login_row(facts: dict, harness: str, node: str, references: dict[str, str], agent: Row | None) -> Row:
    # A local status command cannot prove that the service accepts a real turn.
    if not facts["logins"].get(harness):
        detail = {"refused": "the service refused the login", "malformed": "the access token is malformed"}.get(
            facts.get("login_status", {}).get(harness), "not logged in where agents run or status unavailable")
    elif agent and agent.state == OK:
        return Row(f"{harness} login", OK, "status passed and the agent answered")
    elif agent and agent.detail in ("the service refused the first turn", "agent login failed"):
        detail = agent.detail
    else:
        return Row(f"{harness} login", FAILED, "status passed but a real turn could not be verified",
                   f"check the {harness} agent result")
    return login_failure(node, harness, references, detail)


def git_row(facts: dict, expected: str) -> Row:
    if not expected.strip(" <>"):
        return Row("git identity", FAILED, "missing git identity on the renting machine", "set user.name and user.email there")
    if facts["git"] == expected:
        return Row("git identity", OK, expected)
    return Row("git identity", FAILED, facts.get("git_error") or f"commits as {facts['git']}, not {expected}", "--repair")


def repository_row(facts: dict, commit: str) -> Row:
    if not commit:
        return Row("repository", MISSING, "no commit in the caller's folder", "use --cwd with a Git checkout")
    found = facts.get("repository") or {}
    if found.get("head") != commit:
        have = f"is at {found['head'][:12]}" if found.get("head") else "is not on the box"
        return Row("repository", FAILED, f"{found.get('dir') or 'the repository'} {have}, not at {commit[:12]}", "--repair")
    if found["wrong"]:
        return Row("repository", FAILED, f"submodules not at their commit: {', '.join(found['wrong'])}", "--repair")
    return Row("repository", OK, f"{found['dir']} at {commit[:12]}, {found['submodules']} submodules")


def _binding(facts: dict) -> dict:
    return {key: facts["bridge"][key] for key in ("code", "unit", "boot")}


def proven(facts: dict, name: str) -> dict | None:
    """The proof of row `name` while what it is bound to is unchanged."""
    proof = facts["proofs"].get(name)
    now = _binding(facts)
    if not proof or proof.get("at", 0) <= facts["proofs"].get("repaired", 0):
        return None
    return proof if all(proof.get(key) == now[key] for key in BOUND_TO[name]) else None


def came_back(facts: dict) -> bool:
    """Whether this boot itself shows the bridge starting alone, with the unit it has now."""
    found = facts["bridge"]
    prior = facts["proofs"].get(REBOOT_ROW, {})
    if not (prior.get("boot") and prior["boot"] != found["boot"] and prior.get("unit") == found["unit"]
            and prior.get("at", 0) > facts["proofs"].get("repaired", 0) and found["service"] and found["boot"]):
        return False
    return bool(found["booted"]) and max(found["unit_changed"], facts["proofs"].get("repaired", 0)) < found["booted"] \
        and 0 <= found["started"] - found["booted"] < BOOT_SECONDS


# --- the check ----------------------------------------------------------------------------------------

class CallerProbe:
    """One process per check because Claude registers a session by PID."""

    def __init__(self, node: str):
        ident = box_probe.stub_id()
        self.address = f"claude:{ident}"
        self.route = f"{node}/{self.address}"
        self.process = subprocess.Popen([sys.executable, str(stub.BINARY), "--session-id", ident],
                                        cwd=box_probe.check_folder(), stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + box_probe.REGISTER_SECONDS
        while self.process.poll() is None and time.monotonic() < deadline:
            if session := next((s for s in claude.list_sessions() if s.id == ident and s.pid == self.process.pid), None):
                self.session = session
                return
            time.sleep(0.1)
        self.close()
        raise CheckError("the caller's test session did not register")

    def ask(self, to: str, word: str) -> None:
        router.send(to, stub.question(word), self.session)

    def heard(self, body: str, wait: float = 0) -> list[str]:
        return box_probe.heard(self.address, body, wait)["from"]

    def close(self) -> None:
        self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        if path := box_probe.transcript_path(self.address):
            path.unlink(missing_ok=True)


class Checker:
    """One run against `node`; `link` is remote.py, `item` the registered box when this machine manages it."""

    def __init__(self, node: str, link, caller: CallerProbe, item: box.Box | None = None, peer: str = "",
                 harnesses: tuple[str, ...] = ("claude", "codex"), cwd: str = "", commit: str = "",
                 identity: str = "", digest: str = "", fresh_reboot: bool = False,
                 read: Callable[[str], str] = lambda address: "", say: Callable[[str], None] = lambda line: None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 references: dict[str, str] | None = None, broker: str = "",
                 peers: Callable[[], Iterable[str]] = tuple):
        self.node, self.link, self.caller, self.item, self.peer = node, link, caller, item, peer
        self.harnesses, self.cwd, self.commit, self.identity = harnesses, cwd, commit, identity
        self.digest, self.fresh_reboot, self.read, self.say = digest, fresh_reboot, read, say
        self.sleep, self.clock = sleep, clock
        self.broker, self.peers = broker, peers
        self.timings = {}
        self.peer_warnings = []
        self.references = references if references is not None else (item.env if item else {})

    def step(self, step: str, timeout: float = 60, node: str = "", **fields) -> dict:
        return self.link.call(node or self.node, "box-check", timeout=timeout, step=step, **fields)

    def facts(self, timeout: float = 90, bridge_only: bool = False) -> dict:
        if bridge_only:
            return self.step("facts", timeout=timeout, bridge_only=True)
        checkout = {}
        if self.commit:
            checkout = {"name": Path(box_create.remote_folder(self.cwd)).name, "commit": self.commit}
        return self.step("facts", timeout=timeout, **checkout)

    def _answered(self, changed: Callable[[dict], bool], bridge_only: bool = False) -> dict | None:
        """The box's facts once `changed` holds; None when that takes longer than RETURN_SECONDS."""
        deadline = self.clock() + RETURN_SECONDS
        while self.clock() < deadline:
            try:
                found = self.facts(timeout=30, bridge_only=bridge_only)
                if changed(found):
                    return found
            except self.link.Unreachable:
                pass
            self.sleep(3.0)
        return None

    def attempt(self, name: str, work: Callable[[], Row], elapsed: float = 0) -> Row:
        """`work`'s row; an error is that row's failure and never hides the other rows."""
        started = self.clock()
        try:
            row = work()
        except (self.link.Unreachable, self.link.Refused, CheckError, router.LiveError, box.BoxError, OSError) as error:
            row = Row(name, FAILED, str(error))
        except Exception as error:  # Whatever broke, the box is not proven and the other rows still count
            logger.warning("%s could not be checked (%s)", name, type(error).__name__)
            row = Row(name, FAILED, f"the check itself failed: {type(error).__name__}")
        if name == PEER_ROW and self.peer_warnings:
            row.warning = pack.redact("; ".join(self.peer_warnings))[0]
            self.say(f"warning: {row.warning}")
        row.seconds = round(elapsed + self.clock() - started, 2)
        self.say(f"{row.state:<12} {row.name}: {row.detail} ({row.seconds:g}s)")
        return row

    @contextmanager
    def probe(self, node: str = "", harness: str = ""):
        """End the test session even when the exchange fails."""
        started = (self.step("probe-agent", timeout=180, harness=harness) if harness
                   else self.step("probe-start", timeout=90, node=node))
        try:
            yield started["address"]
        finally:
            try:
                self.step("probe-stop", node=node, address=started["address"], tmux=started["tmux"])
            except (self.link.Unreachable, self.link.Refused):
                if node:
                    self.peer_warnings.append(f"could not confirm cleanup of {started['tmux']} on {node}")
                else:
                    raise CheckError(f"could not confirm the end of the test session on {self.node}") from None

    # --- rows ---

    def to_box(self, address: str, wait: float = ANSWER_SECONDS, name: str = "message caller -> box") -> Row:
        word, route = new_word(), f"{self.node}/{address}"
        self.caller.ask(route, word)
        if name.endswith(" agent"):
            # A refused turn never answers. Do not spend the full agent timeout waiting for it.
            for delay in (10, wait - 10):
                senders = self.caller.heard(stub.answer(word), delay)
                if senders:
                    break
                if self.step("probe-refused", address=address).get("refused"):
                    return Row(name, FAILED, "the service refused the first turn")
        else:
            senders = self.caller.heard(stub.answer(word), wait)
        if route in senders:
            return Row(name, OK, f"{route} answered")
        return Row(name, FAILED, f"answered by {senders[0]}, not {route}" if senders
                   else f"delivered or not, no answer came back within {wait:g}s")

    def ask_and_wait(self, address: str, to: str, node: str = "") -> list[str]:
        word = new_word()
        result = self.step("probe-ask", address=address, to=to, word=word, node=node,
                           wait=ANSWER_SECONDS, timeout=ANSWER_SECONDS + 30)
        if "from" not in result:
            # A peer may need a separate request to read the answer.
            result = self.step("probe-heard", node=node, timeout=ANSWER_SECONDS + 30,
                               address=address, body=stub.answer(word), wait=ANSWER_SECONDS)
        return result["from"]

    def from_box(self, address: str, to: str, name: str) -> Row:
        """`address` on the box asks `to`, and must receive the answer in its own session."""
        senders = self.ask_and_wait(address, to)
        if to in senders:
            return Row(name, OK, f"{to} answered")
        return Row(name, FAILED, f"answered by {senders[0]}, not {to}" if senders
                   else f"{to} did not answer within {ANSWER_SECONDS:g}s")

    def with_peer(self, address: str, facts: dict) -> Row:
        """A missing peer cannot disprove the route. An answered control message can."""
        skipped = []
        for peer in ([self.peer] if self.peer else self.peers()):
            self.say(f"trying peer {peer}")
            result = None
            try:
                # A lease can outlive a bridge. First make a short request that starts nothing.
                if not self.peer:
                    self.step("activity", node=peer, timeout=10)
                with self.probe(peer) as other:
                    route = f"{peer}/{other}"
                    try:
                        row = self.from_box(address, route, PEER_ROW)
                    except (self.link.Refused, self.link.Unreachable) as error:
                        row = Row(PEER_ROW, FAILED, str(error))
                    if row.state == OK:
                        result = row
                        self.save(PEER_ROW, peer=peer)
                        self.complete_peer(peer, other, address)
                    else:
                        word = new_word()
                        self.caller.ask(route, word)
                        if route in self.caller.heard(stub.answer(word), 15):
                            result = Row(PEER_ROW, FAILED, f"{peer} answered the caller but not {self.node}: {row.detail}")
            except (self.link.Unreachable, self.link.Refused, CheckError, router.LiveError) as error:
                if result is not None:
                    result = Row(PEER_ROW, FAILED, f"{peer}: {error}")
                else:
                    skipped.append(f"{peer}: {error}")
            else:
                if result is None:
                    skipped.append(f"{peer} did not answer the caller either")
            if result is not None:
                return Row(PEER_ROW, result.state, "; ".join([*skipped, result.detail]))
        if not skipped and (proof := proven(facts, PEER_ROW)):
            return Row(PEER_ROW, OK, f"observed with {proof.get('peer')} {_age(proof)}")
        return Row(PEER_ROW, MISSING, "; ".join(skipped) or "no other box is online",
                   "create a second box, or name one with --peer")

    def complete_peer(self, peer: str, other: str, address: str) -> None:
        """The same exchange the other way, kept on the peer: a first box has no one to prove it with."""
        to = f"{self.node}/{address}"
        try:
            if to in self.ask_and_wait(other, to, node=peer):
                self.save(PEER_ROW, node=peer, peer=self.node)
        except (self.link.Unreachable, self.link.Refused) as error:
            logger.warning("%s keeps no proof of this exchange: %s", peer, pack.redact(str(error))[0])

    def board(self) -> Row:
        there, here = f"check {new_word()}", f"check {new_word()}"
        posted = self.step("board-post", text=there)["id"]
        try:
            if not box_probe.board_has(there):
                return Row("board", FAILED, "a post written on the box cannot be read here")
        finally:
            self.step("board-remove", post=posted)
        mine = box_probe.board_post(here)["id"]
        try:
            found = self.step("board-has", text=here)["found"]
        finally:
            box_probe.board_remove(mine)
        return Row("board", OK if found else FAILED, "read on both sides" if found
                   else "a post written here cannot be read on the box")

    def transcript(self, address: str) -> Row:
        route, name = f"{self.node}/{address}", "transcripts"
        deadline = self.clock() + ARCHIVE_SECONDS
        while self.clock() < deadline:
            if stub.TITLE in self.read(route):
                return Row(name, OK, f"{route} is readable here")
            self.sleep(5.0)
        return Row(name, FAILED, f"{route} is not in the archive after {ARCHIVE_SECONDS:g}s")

    def agent(self, harness: str) -> Row:
        """A real agent started, asked and answering in both directions: the only proof of its login."""
        name = f"{harness} agent"
        with self.probe(harness=harness) as address:
            row = self.to_box(address, AGENT_SECONDS, name)
            if row.state != OK:
                return row
            return self.from_box(address, self.caller.route, name)

    def credential_files(self) -> Row:
        found = self.step("credential-files", names=sorted(self.references), timeout=120)
        if found["count"]:
            return Row("credentials on disk", FAILED, f"{found['count']} files: {', '.join(found['files'])}",
                       "remove the exposed files, rotate their credentials and update the box setup")
        return Row("credentials on disk", OK, "0 files in ~/.codex and ~/.claude contain a configured value")

    def kill(self, address: str, facts: dict) -> Row:
        if proof := proven(facts, KILL_ROW):
            return Row(KILL_ROW, OK, f"observed {_age(proof)}")
        killed = self.step("bridge-kill")
        self.sleep(killed["after"] + 2)
        word = new_word()
        # Posted while the bridge is down: it must arrive once, neither lost nor doubled.
        self.caller.ask(f"{self.node}/{address}", word)
        back = self._answered(lambda found: found["bridge"]["pid"] != killed["pid"], bridge_only=True)
        if back is None:
            return Row(KILL_ROW, FAILED, f"the bridge did not come back within {RETURN_SECONDS:g}s", "--repair")
        if bridge_row(back, self.node).state != OK:
            return Row(KILL_ROW, FAILED, "the replacement bridge is not running under the expected service", "--repair")
        if self.caller.heard(stub.answer(word), ANSWER_SECONDS) != [f"{self.node}/{address}"]:
            return Row(KILL_ROW, FAILED, "a message sent while the bridge was down got no answer")
        received = self.step("probe-heard", address=address, body=f"one-conv check {word}")["from"]
        times = len(received)
        if times != 1:
            return Row(KILL_ROW, FAILED, f"a message sent while the bridge was down arrived {times} times")
        if received != [self.caller.route]:
            return Row(KILL_ROW, FAILED, "the queued question came from another session")
        self.save(KILL_ROW)
        return Row(KILL_ROW, OK, "it came back and delivered what waited, once")

    def reboot(self, facts: dict) -> tuple[Row, dict]:
        """The restart row, and the box's facts after it."""
        if not self.fresh_reboot:
            if proof := proven(facts, REBOOT_ROW):
                return Row(REBOOT_ROW, OK, f"observed {_age(proof)}"), facts
            if came_back(facts):
                self.save(REBOOT_ROW)
                return Row(REBOOT_ROW, OK, "the bridge started by itself at this boot"), facts
        before = facts["bridge"]["boot"]
        if not before or facts["bridge"]["node"] != self.node:
            return Row(REBOOT_ROW, FAILED, "cannot verify the VM's node and boot id"), facts
        deadline = self.clock() + RETURN_SECONDS
        while True:
            current = self.step("activity")
            at_work = current["sessions"] + current["others"]
            # A probe can leave the registry and the session list at different times.
            if not current["probes"]:
                break
            if self.clock() >= deadline:
                return Row(REBOOT_ROW, FAILED, "another box check is still using the VM"), facts
            self.sleep(2)
        if at_work:
            return Row(REBOOT_ROW, FAILED, f"not observed: a restart would end what runs on the box: {', '.join(at_work[:5])}",
                       "check again once it is done"), facts
        for action in ("stop", "start"):
            started = self.clock()
            self.power(action)
            self.timings[action] = round(self.clock() - started, 2)
        # Over the relay only: an ssh login would start the user's services and hide that they do not start alone.
        back = self._answered(lambda found: found["bridge"]["boot"] != before, bridge_only=bool(self.item))
        if back is None:
            return Row(REBOOT_ROW, FAILED, f"the bridge did not come back within {RETURN_SECONDS:g}s of the start",
                       "--repair"), facts
        if not back["bridge"]["boot"] or bridge_row(back, self.node).state != OK:
            return Row(REBOOT_ROW, FAILED, "the expected bridge service did not start at boot", "--repair"), facts
        if self.item:
            box.push_env(self.item)
            back = self.facts()
        self.save(REBOOT_ROW)
        return Row(REBOOT_ROW, OK, "the bridge came back with nobody logged in"), back

    def power(self, action: str) -> None:
        if self.item:
            {"stop": box.stop, "start": box.start}[action](self.item)
        else:
            self.link.call(self.broker or self.link.broker(self.node), f"box-{action}", timeout=900, name=self.node)

    def save(self, name: str, node: str = "", **extra) -> None:
        self.step("proof-save", node=node, row=name, **extra)

    # --- the run ---

    def run(self) -> list[Row]:
        started = self.clock()
        try:
            facts = self.facts()
        except self.link.Refused as error:
            return [Row("bridge", FAILED, f"it refused the check: {error}", "--repair")]
        except self.link.Unreachable as error:
            return [Row("bridge", FAILED, f"no answer: {error}", "--repair")]
        if "probes" not in facts:
            return [Row("bridge", FAILED, "the bridge lacks checks for active test sessions", "--repair")]
        observed = self.clock() - started
        rows = []
        # The board and agents need no stub. Wait for every request before killing the bridge.
        with ThreadPoolExecutor(5 + len(self.harnesses)) as pool:
            jobs = [pool.submit(self.attempt, "board", self.board)]
            jobs += [pool.submit(self.attempt, f"{h} agent", lambda h=h: self.agent(h))
                     for h in self.harnesses if facts["logins"].get(h)]
            try:
                with self.probe() as address:
                    jobs += [pool.submit(self.attempt, name, work) for name, work in [
                        ("message caller -> box", lambda: self.to_box(address)),
                        ("message box -> caller", lambda: self.from_box(address, self.caller.route, "message box -> caller")),
                        (PEER_ROW, lambda: self.with_peer(address, facts)),
                        ("transcripts", lambda: self.transcript(address))]]
                    rows += [job.result() for job in jobs]
                    rows.append(self.attempt(KILL_ROW, lambda: self.kill(address, facts)))
            except (self.link.Unreachable, self.link.Refused, CheckError) as error:
                if not rows:
                    rows += [job.result() for job in jobs]
                rows.append(Row("test session", FAILED, str(error), "--repair"))

        def restarted() -> Row:
            nonlocal facts
            row, after = self.reboot(facts)
            if after is not facts:
                if any(after["bridge"][key] != facts["bridge"][key] for key in ("code", "unit")):
                    row = Row(REBOOT_ROW, FAILED, "one-conv or the service changed during the restart", "check again")
                facts = after
            return row

        rows.append(self.attempt(REBOOT_ROW, restarted))
        rows += [self.attempt(name, work, observed) for name, work in [
            ("bridge", lambda: bridge_row(facts, self.node)),
            ("one-conv version", lambda: version_row(facts, self.digest)),
            ("tools", lambda: tools_row(facts)),
            ("git identity", lambda: git_row(facts, self.identity)),
            ("repository", lambda: repository_row(facts, self.commit)),
        ]]
        for harness, (_, login, _) in box_create.LOGINS.items():
            if harness not in self.harnesses:
                rows.append(Row(f"{harness} login", NOT_SETUP, "outside this check", f"on the box: {login}"))
        if "claude" in self.harnesses and "claude_yolo" in facts:
            detail = ("accepted by the user on this machine" if facts["claude_yolo"] is True else
                      "not accepted by the user on this machine; --mode auto works")
            rows.append(self.attempt("claude yolo mode", lambda: Row("claude yolo mode", "info", detail), observed))
        if not self.harnesses:
            rows.append(Row("agent login", FAILED, "no harness configured", "set a login reference or name --harness"))
        if self.references:
            rows.append(self.attempt("credentials on disk", self.credential_files))
        for harness in self.harnesses:
            agent = next((row for row in rows if row.name == f"{harness} agent"), None)
            login = login_row(facts, harness, self.node, self.references, agent)
            login.seconds = round(observed + (agent.seconds if agent else 0), 2)
            self.say(f"{login.state:<12} {login.name}: {login.detail} ({login.seconds:g}s)")
            rows.append(login)
        return rows


def _age(proof: dict) -> str:
    return f"on {time.strftime('%Y-%m-%d %H:%M', time.localtime(proof.get('at') or 0))}"


def online_peers(node: str, link, hub: hubclient.HubClient, managed: set[str] | None = None):
    """Prefer local Coder boxes. Reuse the target broker's listing when it is already known."""
    local = box.load()
    try:
        rows = hub.request("GET", "/v1/nodes")["nodes"]
    except (hubclient.HubUnavailable, hubclient.HubRefused):
        return
    online = [row["node"] for row in rows if row.get("online") and row["node"] not in (node, hub.node)]
    yield from (name for name in online if name in local and local[name].provider == "coder")
    if managed is None:
        try:
            managed = {row["node"] for row in link.call(link.broker(), "box-list")["boxes"]}
        except (link.Refused, link.Unreachable):
            return
    yield from (name for name in online if name in managed and name not in local)


def repair(node: str, link, item: box.Box | None, cwd: str, commit: str) -> None:
    """Set the box up again: tools, version, service, relay, git identity and variables, then its code."""
    if item:
        box_create.set_up(item, replace=True)
    else:
        link.call(link.broker(node), "box-repair", timeout=1500, name=node)
    link.call(node, "box-check", step="proof-save", row="repaired")
    if commit:
        link.send_checkout(node, cwd)


def check(node: str, cwd: str, *, peer: str = "", harnesses: tuple[str, ...] = (),
          repairing: bool = False, fresh_reboot: bool = False, link=None, read: Callable[[str], str] = lambda address: "",
          say: Callable[[str], None] = lambda line: None) -> dict:
    """{node, verdict, rows, repaired}: a check, and with `repairing` a repair and a second check when it failed."""
    started = time.monotonic()
    if peer == node:
        raise CheckError(f"{node} cannot be its own peer: name another box with --peer")
    if link is None:
        from . import remote as link
    hub = hubclient.configured()
    if hub is None:
        raise CheckError("this machine is not on a relay: run `one-conv live join` first")
    if hub.node in (node, peer):
        raise CheckError("the caller cannot be the box or its peer")
    local = box.load()
    configured = {key: set(item.env) for key, item in local.items() if item.provider == "coder"}
    manager = ""
    if node in configured:
        name, email = box_setup.git_identity()
        identity = f"{name} <{email}>"
    for target in (node, peer):
        if not target or target in configured:
            continue
        if target in local:
            raise CheckError(f"{target} is not a Coder box")
        try:
            broker = link.broker(target)
            listing = link.call(broker, "box-list")
        except (link.Refused, link.Unreachable):
            raise CheckError(f"cannot confirm that {target} is a registered box") from None
        configured.update({row["node"]: set(row["env"]) for row in listing["boxes"] if row["node"] not in local})
        if target not in configured:
            raise CheckError(f"{target} is not a registered box")
        if target == node:
            manager = broker
            identity = listing.get("identity")
            if not identity:
                raise CheckError(f"update one-conv on {broker} to check the box's git identity")
    item, commit = local.get(node), box_create._git(cwd, "rev-parse", "--verify", "HEAD")
    harnesses = tuple(dict.fromkeys(harnesses)) or tuple(
        h for h, (_, _, keys) in box_create.LOGINS.items() if configured[node].intersection(keys))
    caller = CallerProbe(hub.node)
    try:
        timings = {"setup": round(time.monotonic() - started, 2)}

        def once(fresh: bool) -> list[Row]:
            checker = Checker(node, link, caller, item, peer, harnesses, cwd, commit, identity,
                              box_probe.code_digest(), fresh, read, say, sleep=time.sleep, broker=manager,
                              peers=lambda: online_peers(node, link, hub, set(configured) if manager else None),
                              references=item.env if item else dict.fromkeys(configured[node], ""))
            found = checker.run()
            timings.update(checker.timings)
            return found
        rows, repaired = once(fresh_reboot), False
        if repairing and verdict(rows) == FAILED:
            say(f"repairing {node}")
            try:
                repair(node, link, item, cwd, commit)
            except (link.Refused, link.Unreachable, box.BoxError, OSError, subprocess.SubprocessError) as error:
                raise CheckError(f"{node}: repair failed during setup or checkout ({type(error).__name__})") from None
            rows, repaired = once(False), True
    finally:
        caller.close()
    timings["total"] = round(time.monotonic() - started, 2)
    return {"node": node, "verdict": verdict(rows), "repaired": repaired, "rows": [asdict(row) for row in rows],
            "seconds": timings}


def lines(report: dict) -> list[str]:
    """The report as text; only a box whose every row was observed is called ready."""
    out = []
    for row in report["rows"]:
        out.append(f"{row['state']:<12} {row['name']}: {row['detail']} ({row.get('seconds', 0):g}s)")
        if row.get("warning"):
            out.append(f"{'':<12} warning: {row['warning']}")
        if row["fix"] and row["state"] != OK:
            fix = f"one-conv live box check {report['node']} --repair" if row["fix"] == "--repair" else row["fix"]
            out.append(f"{'':<12} fix: {fix}")
    if times := report.get("seconds"):
        out.append("time: " + ", ".join(f"{key} {duration:g}s" for key, duration in times.items()))
    missing = ", ".join(row["name"] for row in report["rows"] if row["state"] not in NONBLOCKING)
    out.append({READY: f"{report['node']} is ready", UNPROVEN: f"{report['node']} works; not observed: {missing}",
                FAILED: f"{report['node']} failed: {missing}"}[report["verdict"]])
    return out
