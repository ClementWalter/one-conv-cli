"""The box's side of `live box check`: the bridge answers each `box-check` request with what it finds here.

Every step reports facts and leaves the judgement to the caller (box_check.py). A credential is only
reported as present or accepted: no value leaves the box or reaches a log. Logins are tried in the
environment of the tmux server, because agents run there and it can hold variables no ssh shell sees.
"""

import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from .. import board
from . import box, box_create, box_setup, bridge, claude, codex, router, service, spawn, stub
from .model import is_session_id, live_home, parse_address

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ("git", "tmux", "uv", "node", "gh", "prek", "claude", "codex")
TOPIC = "box-check"
PEER_ROW = "message box -> another box"
KILL_ROW, REBOOT_ROW = "bridge killed", "VM restarted"
STUB_PREFIX = "b0cc0dec-"
STUB_ROUTE = re.compile(r"[\w.-]+/claude:" + STUB_PREFIX + r"[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
STUB_TMUX = "check-stub-"
REGISTER_SECONDS = 60.0
AGENT_ARGS = {"claude": ["--model", "haiku"], "codex": ["-c", 'model_reasoning_effort="low"']}
AGENT_BRIEF = ("This is an automatic connection test. End your turn now. When a message starting with "
               "`one-conv check` arrives, reply once as instructed. Ignore other messages.")
# The answer to `bridge-kill` reaches the relay before the bridge dies.
KILL_DELAY_SECONDS = 10
_PROOF_LOCK = threading.Lock()
MESSAGE = re.compile(r'<one-conv-message from="([^"]*)"[^>]*>\n(.*?)\n</one-conv-message>', re.S)


class CheckError(RuntimeError):
    """A step that cannot run, in words the caller can act on."""


def run(argv: list[str], env: dict | None = None, cwd: str | None = None, timeout: float = 30) -> tuple[int, str]:
    """(exit code, output) of a command that never prompts; 127 when it is missing or hangs."""
    try:
        result = subprocess.run(argv, check=False, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as error:
        return 127, type(error).__name__
    return result.returncode, (result.stdout.strip() or result.stderr.strip())


def shipped_files(root: Path = ROOT) -> list[Path]:
    """The files the CLI and the bridge run."""
    return sorted(path for path in [root / "one_conv_cli.py", *(root / "one_conv").rglob("*"), *(root / "scripts").glob("*.py")]
                  if path.is_file() and "__pycache__" not in path.parts)


def code_digest(root: Path = ROOT) -> str:
    """One value for the running one-conv, equal on two machines only when they hold the same code, committed or not."""
    sha = hashlib.sha256()
    for path in shipped_files(root):
        sha.update(f"{path.relative_to(root)}\0".encode() + hashlib.sha256(path.read_bytes()).digest())
    return sha.hexdigest()[:16]


def agent_env() -> dict[str, str]:
    """The environment an agent started here gets: this process's, then the tmux server's own variables."""
    env = dict(os.environ)
    code, text = run(["tmux", "show-environment", "-g"])
    for line in text.splitlines() if code == 0 else []:
        name, separator, value = line.partition("=")
        if separator:
            env[name] = value
    return env


def tools(env: dict) -> dict[str, str]:
    """Tool -> the first line of its version, empty when it is missing or does not run."""
    def version(tool: str) -> str:
        if not shutil.which(tool, path=env.get("PATH")):
            return ""
        code, text = run([tool, "-V" if tool == "tmux" else "--version"], env)
        return text.splitlines()[0][:80] if code == 0 and text else ""
    with ThreadPoolExecutor(len(TOOLS)) as pool:
        return dict(zip(TOOLS, pool.map(version, TOOLS)))


def login_status(env: dict) -> dict[str, str]:
    """Only explicit authentication failures prove rejection. A timeout says nothing about a token."""
    results = {}
    for harness, (check, _, _) in box_create.LOGINS.items():
        code, output = run(["sh", "-c", check], env)
        if code == 0:
            results[harness] = "accepted"
        elif re.search(r"\bstatus[: ]+(401|403)\b", output, re.I):
            results[harness] = "refused"
        elif harness == "codex" and "failed to decode" in output.lower() and "jwt format" in output.lower():
            results[harness] = "malformed"
        else:
            results[harness] = "unknown"
    return results


def refused_turn(name: str) -> bool:
    """A local Claude login can pass its status command and fail the first API call."""
    footer = spawn.screen(name, lines=12).splitlines()
    return any(re.match(r"^\W*(?:Please run /login\W+)?API Error: (?:401|403)\b", line) for line in footer)


def credential_files(names: list[str]) -> dict:
    """Compare on the box. Neither the file contents nor the values go into a reply."""
    env = agent_env()
    if not names or any(not env.get(name) for name in names):
        raise CheckError("cannot check files without all the configured variables in the agents' environment")
    values = {os.fsencode(env[name]) for name in names}
    overlap = max(map(len, values)) - 1
    home, files = Path.home(), []

    def contains_value(path: Path) -> bool:
        with path.open("rb") as stream:
            tail = b""
            while chunk := stream.read(1024 * 1024):
                data = tail + chunk
                if any(value in data for value in values):
                    return True
                tail = data[-overlap:] if overlap else b""
        return False

    def scan(folder: Path) -> None:
        for path in folder.iterdir():
            if path.is_symlink():
                continue
            if path.is_dir():
                scan(path)
            elif path.is_file() and contains_value(path):
                name = str(path.relative_to(home))
                files.append("[redacted]" if any(value in os.fsencode(name) for value in values) else name)

    try:
        for directory in (home / ".codex", home / ".claude"):
            if directory.exists():
                scan(directory)
    except OSError:
        raise CheckError("could not read all the agent files") from None
    return {"count": len(files), "files": sorted(files)[:20]}


def git_identity() -> str:
    """`name <email>` of a commit really made here, in a repository thrown away after."""
    with tempfile.TemporaryDirectory() as folder:
        run(["git", "init", "-q", folder])
        code, _ = run(["git", "-C", folder, "commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "check"])
        if code:
            raise CheckError("git cannot commit on this box; check user.name, user.email and commit hooks")
        return run(["git", "-C", folder, "log", "-1", "--format=%an <%ae>"])[1]


def repository(folder: str) -> dict:
    """The commit checked out in `folder`, and each submodule, nested ones included, that is not at its recorded commit."""
    code, head = run(["git", "-C", folder, "rev-parse", "HEAD"])
    if code:
        return {"dir": folder, "head": "", "submodules": 0, "wrong": []}
    # Read untrimmed: the first column of each line is the state.
    result = subprocess.run(["git", "-C", folder, "submodule", "status", "--recursive"], check=False,
                            capture_output=True, text=True, timeout=120)
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    wrong = [line[1:].split()[1] for line in lines if line[0] != " "]
    if result.returncode:
        wrong.append("git could not inspect all submodules")
    return {"dir": folder, "head": head, "submodules": len(lines), "wrong": wrong}


def boot() -> tuple[str, float]:
    """(boot id, time the kernel started); empty and 0 on a system without /proc."""
    try:
        ident = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        started = next(float(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                       if line.startswith("btime "))
    except (OSError, StopIteration):
        return "", 0.0
    return ident, started


def managed_service() -> bool:
    """Only a provisioned box running under its enabled service can recover from a kill."""
    try:
        if box_setup.BASHRC_MARK not in (Path.home() / ".bashrc").read_text():
            return False
    except OSError:
        return False
    code, text = run(["systemctl", "--user", "show", service.UNIT, "-p", "MainPID,ActiveState,UnitFileState"])
    state = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if code or state.get("ActiveState") != "active" or state.get("UnitFileState") != "enabled":
        return False
    # uv can be the unit's main process and Python its child.
    pid = os.getpid()
    while pid > 1:
        if str(pid) == state.get("MainPID"):
            return True
        code, parent = run(["ps", "-o", "ppid=", "-p", str(pid)])
        if code or not parent.isdigit() or int(parent) == pid:
            break
        pid = int(parent)
    return False


def bridge_facts(node: str) -> dict:
    unit, state = service.path(), bridge.status()
    boot_id, booted = boot()
    linger = run(["loginctl", "show-user", run(["id", "-un"])[1], "-p", "Linger", "--value"])[1] == "yes" \
        if sys.platform.startswith("linux") else True
    installed = unit.is_file()
    return {"node": node, "pid": os.getpid(), "started": state.get("started") or 0, "service": installed and managed_service(),
            "linger": linger, "boot": boot_id, "booted": booted,
            "unit": hashlib.sha256(unit.read_bytes()).hexdigest()[:16] if installed else "",
            "unit_changed": unit.stat().st_mtime if installed else 0,
            "code": code_digest(), "code_changed": max(path.stat().st_mtime for path in shipped_files())}


def check_folder() -> Path:
    """Where the check's own sessions work, away from any project."""
    folder = live_home() / "check"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def proof_path() -> Path:
    return live_home() / "box-proof.json"


def proofs() -> dict:
    """What earlier checks observed on this box and cannot repeat at will, by row."""
    try:
        data = json.loads(proof_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def tmux_sessions() -> dict[str, str]:
    """Bind the session id to the server too, because tmux reuses ids after a restart."""
    code, text = run(["tmux", "list-sessions", "-F", "#{session_name}\t#{pid}:#{session_id}:#{session_created}"])
    if code:
        if code == 1 and ("no server running" in text or "No such file" in text):
            return {}
        raise CheckError("cannot list tmux sessions")
    return dict(line.split("\t", 1) for line in text.splitlines())


def activity() -> dict:
    sessions = tmux_sessions()
    running = {address: row for address, row in proofs().get("probes", {}).items()
               if sessions.get(row["tmux"]) == row["id"]}
    names = {row["tmux"] for row in running.values()}
    code, processes = run(box.TERMINAL_PS)
    if code:
        raise CheckError("cannot check terminal logins")
    servers = {int(identity.partition(":")[0]) for identity in sessions.values()}
    try:
        others = [f"terminal {tty}" for tty in box.coder_terminals(processes, servers)]
    except box.BoxError as error:
        raise CheckError(str(error)) from error
    others += [f"tmux {name}" for name in sessions if name not in names]
    return {"others": others, "probes": list(running),
            "sessions": [s.address for s in router.list_all() if s.address not in running]}


def facts(request: dict, node: str) -> dict:
    from . import remote
    if request.get("bridge_only"):
        return {"bridge": bridge_facts(node)}
    folder = request.get("dir")
    if request.get("commit"):
        folder = str(Path.home() / remote.checkout_path(request["commit"], request["name"]))
    env = agent_env()
    with ThreadPoolExecutor(3) as pool:
        checkout = pool.submit(repository, folder) if folder else None
        found, logged_in = pool.submit(tools, env), pool.submit(login_status, env)
        try:
            identity, error = git_identity(), ""
        except CheckError as failure:
            identity, error = "", str(failure)
        statuses = logged_in.result()
        return {"bridge": bridge_facts(node), "tools": found.result(),
                "logins": {key: status == "accepted" for key, status in statuses.items()},
                "login_status": statuses,
                "claude_yolo": not spawn.unaccepted_mode("claude", spawn.mode_flags("claude", "yolo")),
                "git": identity, "git_error": error, "proofs": proofs(), "folder": str(check_folder()),
                **activity(),
                **({"repository": checkout.result()} if checkout else {})}


def stub_id() -> str:
    return STUB_PREFIX + str(uuid.uuid4())[len(STUB_PREFIX):]


def remember(address: str, name: str, started: float = 0) -> dict:
    def update(kept):
        sessions = tmux_sessions()
        if name not in sessions:
            raise CheckError("the test session ended during registration")
        row = {"tmux": name, "id": sessions[name], "started": started}
        # Forget probes whose tmux server has gone away.
        probes = {key: value for key, value in kept.get("probes", {}).items()
                  if sessions.get(value["tmux"]) == value["id"]}
        return {**kept, "probes": {**probes, address: row}}

    _keep(update)
    return {"address": address, "tmux": name}


def own_agent(address: str) -> dict:
    row = proofs().get("probes", {}).get(address)
    if not row or tmux_sessions().get(row["tmux"]) != row["id"]:
        raise CheckError("not a running session of this check")
    return row


def start_stub(sleep: Callable[[float], None] = time.sleep) -> dict:
    """Start a stub session in tmux and wait until it is listed like any session."""
    ident = stub_id()
    name = STUB_TMUX + ident[-12:]
    spawn.start(name, str(check_folder()), spawn.Launch([str(stub.BINARY), "--session-id", ident], {}))
    deadline = time.monotonic() + REGISTER_SECONDS
    while not any(session.id == ident for session in claude.list_sessions()):
        if time.monotonic() >= deadline or not spawn.tmux_taken(name):
            raise CheckError("the test session did not register")
        sleep(0.5)
    return remember(f"claude:{ident}", name)


def start_agent(harness: str) -> dict:
    """Only this locally launched brief can create an agent probe."""
    if harness not in box_create.LOGINS:
        raise CheckError("unknown agent harness")
    name = "check-agent-" + uuid.uuid4().hex[:12]
    folder = check_folder() / name
    folder.mkdir()
    command = spawn.launch(harness, AGENT_BRIEF, str(folder), AGENT_ARGS.get(harness, []), "ask")
    try:
        row, session = spawn.start_agent(harness, command, str(folder), name, 120, exact_name=True)
    except spawn.NoLogin:
        raise CheckError("agent login failed") from None
    except spawn.NotRegistered as error:
        spawn.stop(error.row)
        raise CheckError(f"{harness} did not register; check the login") from None
    except (OSError, RuntimeError):
        raise CheckError(f"{harness} could not start; check the login") from None
    try:
        return remember(session.address, name, row.started)
    except Exception:
        spawn.stop(row)
        raise


def stop_probe(address: str, name: str) -> dict:
    probe = own_agent(address)
    if probe["tmux"] != name:
        raise CheckError("the test session name does not match")
    if probe["started"]:
        row = spawn.load_registry().get(name)
        if not row or row.address != address or row.started != probe["started"]:
            raise CheckError("the test agent has changed")
        stopped = spawn.stop(row)
    else:
        session_id = probe["id"].split(":")[1]
        stopped = run(["tmux", "kill-session", "-t", session_id])[0] == 0
    if not stopped:
        raise CheckError("could not end the test session")
    _keep(lambda kept: {**kept, "probes": {a: r for a, r in kept["probes"].items() if a != address}})
    return {"stopped": True}


def ask(address: str, to: str, word: str) -> dict:
    """Send `to` the question `word` as the session `address`, which then gets the answer."""
    own_agent(address)
    if not STUB_ROUTE.fullmatch(to) or not re.fullmatch(r"[a-f0-9]{12}", word):
        raise CheckError("a question needs a test session and a random word")
    harness, ident = parse_address(address)
    session = next((s for s in router.list_all(harness) if s.id == ident), None)
    if session is None:
        raise CheckError(f"{address} no longer runs on this box")
    try:
        return {"status": router.send(to, stub.question(word), session)["status"]}
    except router.LiveError as error:
        raise CheckError(str(error)) from None


def transcript_path(address: str) -> Path | None:
    harness, ident = parse_address(address)
    if not is_session_id(ident):
        return None
    if harness == "claude":
        return claude.stored_transcript(ident)
    if harness == "codex":
        return next((codex.codex_home() / "sessions").rglob(f"rollout-*{ident}.jsonl"), None)
    return None


def _strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    return [text for child in children for text in _strings(child)]


def received(path: Path | None, body: str) -> list[str]:
    """Senders of the messages in a transcript whose text holds `body`, one entry per transcript line."""
    senders = []
    for line in path.read_text(errors="replace").splitlines() if path and path.is_file() else []:
        try:
            texts = _strings(json.loads(line))
        except ValueError:
            continue
        found = next((match[1] for text in texts for match in MESSAGE.finditer(text) if body in match[2]), None)
        if found is not None:
            senders.append(found)
    return senders


def heard(address: str, body: str, wait: float = 0, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Who sent `address` a message holding `body`, waiting up to `wait` seconds for the first."""
    deadline = time.monotonic() + wait
    while True:
        senders = received(transcript_path(address), body)
        if senders or time.monotonic() >= deadline:
            return {"from": senders}
        sleep(1.0)


def board_post(text: str) -> dict:
    """Post on the check's own topic; the poster removes it once the other side has read it."""
    try:
        receipt = board.post(board.plan(TOPIC, text), "user", "box check", "box-check")
    except board.BoardError as error:
        raise CheckError(f"the board refused a post: {error}") from None
    return {"id": receipt["id"]}


def board_has(text: str) -> bool:
    try:
        return any(row.get("text") == text for row in board.read_all(TOPIC))
    except board.BoardError as error:
        raise CheckError(f"the board cannot be read: {error}") from None


def board_remove(post: str) -> dict:
    try:
        board.remove(TOPIC, post)
    except board.BoardError as error:
        raise CheckError(f"the board kept a check post: {error}") from None
    return {}


def other_requests(started: float) -> int:
    """Relay requests this bridge took and has not answered, besides the one asking."""
    path = bridge.bridge_dir() / "ingress.db"
    if not path.is_file():
        return 0
    with closing(sqlite3.connect(path)) as db:
        count = db.execute("SELECT count(*) FROM deliveries WHERE outcome IS NULL AND claimed >= ?", (started,)).fetchone()[0]
    return max(0, count - 1)


def kill_bridge(popen=subprocess.Popen) -> dict:
    """SIGKILL this bridge once this answer has left, unless it is working on another request."""
    if not service.path().is_file() or not managed_service():
        raise CheckError("the bridge is not running under this box's active, enabled service")
    if busy := other_requests(bridge.status().get("started") or 0):
        raise CheckError(f"the bridge is working on {busy} other request(s), which killing it would lose")
    pid = os.getpid()
    code = f"import os, time; time.sleep({KILL_DELAY_SECONDS}); os.kill({pid}, {int(signal.SIGKILL)})"
    popen([sys.executable, "-c", code], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL)
    return {"pid": pid, "after": KILL_DELAY_SECONDS}


def _keep(change: Callable[[dict], dict]) -> dict:
    # Requests run in threads of one bridge, and each rewrites the whole file.
    with _PROOF_LOCK:
        path = proof_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".tmp")
        partial.write_text(json.dumps(change(proofs()), indent=1))
        partial.replace(path)
    return {}


def save_proof(name: str, node: str, peer: str = "") -> dict:
    """A caller can name an observation, but cannot supply its time or machine identity."""
    if name == "repaired":
        return _keep(lambda kept: {**kept, name: time.time()})
    if name not in (PEER_ROW, KILL_ROW, REBOOT_ROW):
        raise CheckError("unknown proof")
    found = bridge_facts(node)
    row = {key: found[key] for key in ("unit", "code", "boot")}
    if name == PEER_ROW:
        if not peer or node == peer:
            raise CheckError("a peer proof needs another box")
        row["peer"] = peer
    return _keep(lambda kept: {**kept, name: {**row, "at": time.time()}})


def on_box(request: dict, node: str, settings: dict) -> dict:
    """Answer one `box-check` request; CheckError when its step cannot run."""
    step, text = request.get("step"), lambda key: str(request.get(key) or "")
    if step == "facts":
        return facts(request, node)
    if step == "credential-files":
        return credential_files(request["names"])
    if step == "activity":
        return activity()
    if step == "probe-agent":
        return start_agent(text("harness"))
    if step == "probe-start":
        return start_stub()
    if step == "probe-refused":
        row = own_agent(text("address"))
        return {"refused": bool(row["started"]) and refused_turn(row["tmux"])}
    if step == "probe-stop":
        return stop_probe(text("address"), text("tmux"))
    if step == "probe-ask":
        result = ask(text("address"), text("to"), text("word"))
        if wait := request.get("wait"):
            return heard(text("address"), stub.answer(text("word")), min(float(wait), 150))
        return result
    if step == "probe-heard":
        own_agent(text("address"))
        return heard(text("address"), text("body"), min(float(request.get("wait") or 0), 150))
    if step == "board-post":
        return board_post(text("text"))
    if step == "board-has":
        return {"found": board_has(text("text"))}
    if step == "board-remove":
        return board_remove(text("post"))
    if step == "bridge-kill":
        return kill_bridge()
    if step == "own-agent":
        own_agent(text("address"))
        return {}
    if step == "proof-save":
        return save_proof(text("row"), node, text("peer"))
    raise CheckError(f"this one-conv knows no box check step {step!r}: update it")
