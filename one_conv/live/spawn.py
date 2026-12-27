"""Start an agent in a detached tmux session, briefed and reachable over one-conv.

The harness runs its own interactive TUI, so it registers like any session the user starts
and stays attachable. Its first prompt is the brief (omp gets it through its live inbox once it
registers, since it can leave a command-line prompt unsent), the one-conv MCP tools are pre-approved
through the harness's per-launch flags (Cursor reads them from the allowlist `live install`
writes), and its working directory is trusted. Shell and edit approvals follow `mode`: the user's
own harness settings (`ask`), the harness's reviewed auto mode (`auto`), or no prompts at all (`yolo`).

Claude Code shows a first-run theme picker, a folder-trust question and a "New MCP server found"
question for each `.mcp.json` server, none of which a detached session can answer; before starting
claude, ~/.claude.json gets onboarding marked done (theme `dark` when none is set), the working
directory trusted, and every `.mcp.json` server the folder has no decision for declined, the
question's own default: nothing is enabled. Its bypass-permissions warning is left for the person
to accept once on that machine.

Codex asks before running hooks that are new or changed since they were last trusted. Spawn
answers "Continue without trusting": those hooks stay off for the agent and nothing is trusted.
Codex's only flag for it, `--dangerously-bypass-hook-trust`, would run hooks nobody vetted.

Every spawned agent is recorded in `spawned.json` under the live folder, keyed by its tmux session,
so `live stop` can end it later and refuses to touch sessions it did not start. Agents start side by
side: tmux itself hands out the session name, the file changes under a lock, and a new session
that runs in another spawn's pane is left to that spawn.

An agent on another machine is recorded here as `NODE:session`, a name tmux cannot hold; that
machine's own `spawned.json` is the truth about it (see spawn_remote.py).
"""

import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from pathlib import Path

from . import agy, claude
from .model import LiveSession, live_home

try:
    import fcntl
except ImportError:  # No file locks on Windows, and no tmux either.
    fcntl = None

SPAWNABLE = ("claude", "codex", "cursor", "omp", "agy")
# The command each harness runs as; cursor's agent CLI is `agent`.
HARNESS_CLI = {"claude": "claude", "codex": "codex", "cursor": "agent", "omp": "omp", "agy": "agy"}
# The tools an agent needs to report, ask, follow its peers and share notes; the cloud account tools stay gated.
TOOLS = ("send_message", "set_name", "list_live_sessions", "read_conversation", "search_conversations",
         "pack_conversations", "find_conversations", "board_topics", "board_read", "board_post", "board_search",
         "board_state", "board_vote", "board_same", "board_claim")

# The one-conv commands that touch nothing but one-conv's own notes and messages. agy holds them back because their files lie
# outside the folder. None of them runs another command: `live run`, `live check` and `live spawn` stay with agy's reviewer.
OWN_COMMANDS = tuple(f"one-conv {name}" for name in (
    "board", "local read", "local thread", "local search", "local pack", "local feed", "live ls", "live org", "live subs",
    "live checks", "live names", "live whoami", "live send", "live status"))
# agy may ask about a command or a file whatever its mode, because an organization can say so; it never asks for `TOOLS`.
AGY_UNWATCHED = ("Nobody watches this session. agy may ask before it runs `one-conv` in the shell or reads a file outside "
                 "this folder, a skill's included: such a question is refused and ends your turn. So do "
                 "not open the one-conv skill, this brief replaces it. Call the one-conv tools for whatever they cover "
                 "(read_conversation, board_read, board_post, send_message, list_live_sessions), even where these "
                 "instructions name a command. Leave out a `one-conv` command that has no tool, unless the work cannot "
                 "go on without it. Files that do not belong in this folder (scripts, notes, tests outside git) go in "
                 "{scratch}, which is yours: writing there needs no answer, and writing anywhere else outside this folder does.")

# Per harness: text of a start-up prompt that blocks registration, and the keys that pick its safe choice.
STARTUP_PROMPTS = {"codex": ("Continue without trusting", "3")}

MODES = ("ask", "auto", "yolo")
# Per-harness flags for each mode; `ask` adds none. omp has no reviewed auto mode.
MODE_FLAGS: dict[str, dict[str, list[str]]] = {
    "claude": {"auto": ["--permission-mode", "auto"], "yolo": ["--dangerously-skip-permissions"]},
    "codex": {"auto": ["--approve-for-me"], "yolo": ["--dangerously-bypass-approvals-and-sandbox"]},
    "cursor": {"auto": ["--auto-review"], "yolo": ["--yolo"]},
    "omp": {"yolo": ["--approval-mode", "yolo"]},
    "agy": {"auto": ["--mode", "auto"], "yolo": ["--dangerously-skip-permissions"]},
}


def mode_flags(harness: str, mode: str) -> list[str]:
    """The flags that start `harness` in `mode`; ValueError when the harness has no such mode."""
    if mode == "ask":
        return []
    flags = MODE_FLAGS[harness].get(mode)
    if flags is None:
        raise ValueError(f"{harness} has no {mode} mode: use --mode ask or --mode yolo")
    return flags


@dataclass
class Launch:
    argv: list[str]
    env: dict[str, str]
    # A brief the harness gets through its live inbox once registered, instead of on its command line.
    inbox_brief: str = ""
    # How it approves: one of MODES.
    mode: str = ""
    # A folder of its own for files that do not belong in the working folder; `start` creates it.
    scratch: str = ""


def launch(harness: str, brief: str, cwd: str, extra: list[str], mode: str = "ask") -> Launch:
    """The harness command that opens an interactive session on `brief`."""
    return replace(_command(harness, brief, cwd, extra, mode), mode=mode)


def _command(harness: str, brief: str, cwd: str, extra: list[str], mode: str) -> Launch:
    extra = [*mode_flags(harness, mode), *extra]
    if harness == "claude":
        allowed = ",".join(f"mcp__one-conv__{tool}" for tool in TOOLS)
        return Launch(["claude", *extra, "--allowedTools", allowed, "--", brief], {})
    if harness == "codex":
        approvals = [part for tool in TOOLS
                     for part in ("-c", f'mcp_servers.one-conv.tools.{tool}.approval_mode="approve"')]
        return Launch(["codex", *extra, *approvals, "-c", f'projects={{"{cwd}"={{trust_level="trusted"}}}}', brief], {})
    if harness == "cursor":
        return Launch(["agent", *extra, "--trust", brief], {})
    if harness == "omp":
        # omp can leave a command-line prompt unsent in its editor; its extension inbox always delivers.
        return Launch(["omp", *extra], {}, brief)
    if harness == "agy":
        folders, commands = [], ()
        if mode != "ask":
            # agy asks before it writes outside its folders, and the usual temporary ones are outside.
            folders, commands = [os.path.join(os.path.realpath(tempfile.gettempdir()), f"one-conv-agy-{secrets.token_hex(6)}")], OWN_COMMANDS
            # After the brief: readers of a transcript know a brief by how it opens.
            brief = f"{brief}\n\n{AGY_UNWATCHED.format(scratch=folders[0])}"
        settings = json.dumps(agy.session_settings(cwd, TOOLS, commands, folders))
        argv, env = agy.launch_command(["--settings", settings, *(part for folder in folders for part in ("--add-dir", folder)),
                                        *extra, "--prompt-interactive", brief])
        return Launch(argv, {agy.TOKEN_ENV: env[agy.TOKEN_ENV]}, scratch="".join(folders))
    raise ValueError(f"cannot spawn {harness!r}")


def with_reply_path(brief: str, sender: LiveSession | None, address: str = "") -> str:
    """The brief, headed by who started the agent and where its reports go.

    `address` is the sender's address as the agent must write it, when the agent runs on another machine.
    """
    if sender is None or sender.id.startswith("?"):
        return brief
    address = address or sender.address
    return (f"You were started by {address} with `one-conv live spawn`. Send your reports and "
            f"questions with the one-conv `send_message` tool to `{address}`.\n\n{brief}")


_STARTED_BY = re.compile(r"\s*You were started by (\S+) with `one-conv live spawn`\.")


def started_by(text: str) -> str:
    """The address `with_reply_path` heads a brief with; empty for any other text."""
    found = _STARTED_BY.match(text)
    return found[1] if found else ""


def send_inbox_brief(command: Launch, session: LiveSession, deliver: Callable[[LiveSession, str], str]) -> None:
    """Hands a registered agent the brief its launch held back for its inbox."""
    if command.inbox_brief:
        deliver(session, command.inbox_brief)


def tmux_name(harness: str, cwd: str, taken: Callable[[str], bool]) -> str:
    """`<harness>-<folder>`, numbered when taken; tmux refuses `.` and `:` in names."""
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", f"{harness}-{Path(cwd).name}").strip("-")[:48]
    name, suffix = base, 2
    while taken(name):
        name, suffix = f"{base}-{suffix}", suffix + 1
    return name


def _tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], check=False, capture_output=True, text=True, timeout=30)


# The tmux option that holds an agent's mode: it lives and dies with the session, whoever rewrites the registry.
MODE_OPTION = "@one_conv_mode"


def running() -> dict[str, str]:
    """Every tmux session of this machine, with the mode of the agent in it; empty for one that has none noted."""
    shown = _tmux("list-sessions", "-F", f"#{{session_name}}\t#{{{MODE_OPTION}}}").stdout
    return {name: mode for name, _, mode in (line.partition("\t") for line in shown.splitlines())}


def tmux_taken(name: str) -> bool:
    return _tmux("has-session", "-t", f"={name}").returncode == 0


def claude_config_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(base) / ".claude.json" if base else Path.home() / ".claude.json"


def _mcpjson_servers(cwd: str) -> list[str]:
    try:
        servers = json.loads((Path(cwd) / ".mcp.json").read_text()).get("mcpServers", {})
    except (OSError, ValueError, AttributeError):
        return []
    return sorted(servers) if isinstance(servers, dict) else []


def prepare_claude(cwd: str, path: Path | None = None) -> bool:
    """Mark Claude Code's onboarding done, `cwd` trusted and its undecided `.mcp.json` servers declined;
    True when the file changed."""
    path = path or claude_config_path()
    try:
        config = json.loads(path.read_text())
    except FileNotFoundError:
        config = {}
    except json.JSONDecodeError:
        return False  # Claude Code may be mid-write; leave its file alone.
    before = json.dumps(config, sort_keys=True)
    config["hasCompletedOnboarding"] = True
    config.setdefault("theme", "dark")
    projects = config.setdefault("projects", {})
    servers = _mcpjson_servers(cwd)
    for folder in {cwd, os.path.realpath(cwd)}:
        project = projects.setdefault(folder, {})
        project["hasTrustDialogAccepted"] = True
        decided = {*project.get("enabledMcpjsonServers", []), *project.get("disabledMcpjsonServers", [])}
        if undecided := [name for name in servers if name not in decided]:
            project["disabledMcpjsonServers"] = [*project.get("disabledMcpjsonServers", []), *undecided]
    if json.dumps(config, sort_keys=True) == before:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".one-conv.tmp")
    tmp.write_text(json.dumps(config, indent=2))
    tmp.chmod(0o600)
    tmp.replace(path)
    return True


# The setting under which Claude Code records that a person accepted the first-time warning of a flag.
CLAUDE_MODE_WARNINGS = {"--dangerously-skip-permissions": "skipDangerousModePermissionPrompt"}


class ModeNotAccepted(RuntimeError):
    """The harness would open the first-time warning of its mode, which only a person may accept."""


def flags_of(argv: list[str]) -> list[str]:
    """The arguments of a harness command that come before its brief."""
    return argv[1:argv.index("--")] if "--" in argv else argv[1:]


def mode_warnings(harness: str, flags: list[str]) -> dict[str, str]:
    """The first-time warnings `harness` opens for `flags`: each flag with the setting that records its acceptance."""
    return {flag: setting for flag, setting in CLAUDE_MODE_WARNINGS.items() if flag in flags} if harness == "claude" else {}


def unaccepted_mode(harness: str, flags: list[str], where: str = "this machine", path: Path | None = None) -> str:
    """Why `harness` started with `flags` would wait for a person on this machine, named `where`; empty when it would not.

    Claude Code opens a warning the first time it runs without permission prompts, and records the
    person's acceptance in its settings. A detached session waits on that warning for ever, and
    the acceptance is the person's to give: it is read here, and carried only to the boxes this
    machine sets up (`box_setup.accept_script`).
    """
    warnings = mode_warnings(harness, flags)
    path = path or claude.claude_home() / "settings.json"
    try:
        settings = json.loads(path.read_text()) if warnings else {}
    except (OSError, ValueError):
        settings = {}
    accepted = settings if isinstance(settings, dict) else {}
    flag = next((flag for flag, setting in warnings.items() if accepted.get(setting) is not True), "")
    if not flag:
        return ""
    return (f'Claude Code was never allowed to run with {flag} on {where}: {path} has no "{warnings[flag]}": true. '
            "It would open its warning about that mode, which only the user may accept, and a detached session waits "
            f"on it for ever. The user accepts it once in a terminal on {where} with `claude {flag}`; "
            "--mode auto needs no acceptance.")


class NameTaken(RuntimeError):
    """tmux already runs a session of that name."""


LIVE_DIR = "ONE_CONV_LIVE_DIR"


def in_this_live_folder(env: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """`env` and a command prefix that put a tmux session in this process's live folder.

    A session gets the tmux server's environment, not this process's, and that server may have
    been started from another folder: an agent messages, records and stops its own hires through
    the folder of whoever started it. The variable's mere presence marks a separate folder, so a
    process without it gets a session without it; a relative path is one from this process's folder.
    """
    if LIVE_DIR in env:
        return env, []
    if LIVE_DIR in os.environ:
        return env | {LIVE_DIR: os.path.abspath(os.environ[LIVE_DIR])}, []
    return env, ["env", "-u", LIVE_DIR]


# tmux wakes its own child as soon as somebody stops it. One process in between lets `live pause` freeze an agent.
HOLDER = ["/bin/sh", "-c", '"$@"; exit $?', "one-conv-agent"]


def start(name: str, cwd: str, command: Launch) -> None:
    if Path(command.argv[0]).name == "claude":
        if refusal := unaccepted_mode("claude", flags_of(command.argv)):
            raise ModeNotAccepted(refusal)
        prepare_claude(cwd)
    if command.scratch:
        Path(command.scratch).mkdir(mode=0o700, exist_ok=True)
    env, unset = in_this_live_folder(command.env)
    env_flags = [part for key, value in env.items() for part in ("-e", f"{key}={value}")]
    # tmux looks a command up on its server's PATH, which can be older than this process's: name the file itself.
    program = shutil.which(command.argv[0], path=command.env.get("PATH")) or command.argv[0]
    # Several arguments make tmux exec them as they are, and HOLDER's shell only passes its own on: the brief needs no quoting.
    result = _tmux("new-session", "-d", "-s", name, "-c", cwd, *env_flags, "--", *unset, *HOLDER, program,
                   *command.argv[1:])
    if result.returncode and "duplicate session" in result.stderr:
        raise NameTaken(f"tmux session {name} exists already: pick another name")
    if result.returncode:
        raise RuntimeError(f"tmux could not start {shlex.join(command.argv[:1])}: {result.stderr.strip()}")
    if command.mode:
        _tmux("set-option", "-t", f"={name}:", MODE_OPTION, command.mode)


def start_free(base: str, cwd: str, command: Launch) -> str:
    """Start `command` in tmux session `base`, or `base-2`, `base-3`... when taken; returns the name it got.

    tmux refuses a second session of one name, so two spawns that picked the same name both start.
    """
    name, suffix = base, 2
    while True:
        try:
            start(name, cwd, command)
            return name
        except NameTaken:
            if suffix > 99:
                raise
            name, suffix = f"{base}-{suffix}", suffix + 1


def start_detached(name: str, argv: list[str], note: str = "") -> None:
    """Run a helper that is not an agent in tmux session `name`, on this process's PATH and live folder, with `note` as its mode."""
    env, unset = in_this_live_folder({"PATH": os.environ["PATH"]} if "PATH" in os.environ else {})
    env_flags = [part for key, value in env.items() for part in ("-e", f"{key}={value}")]
    result = _tmux("new-session", "-d", "-s", name, *env_flags, "--", *unset, *argv)
    if result.returncode:
        raise RuntimeError(f"tmux could not start {name}: {result.stderr.strip()}")
    if note:
        _tmux("set-option", "-t", f"={name}:", MODE_OPTION, note)


def attached(name: str) -> bool:
    """Whether a terminal shows tmux session `name` now."""
    return _tmux("display-message", "-p", "-t", f"={name}:", "#{session_attached}").stdout.strip() not in ("", "0")


def pane_pid(name: str) -> int:
    """The process tmux session `name` runs; 0 without one."""
    shown = _tmux("display-message", "-p", "-t", f"={name}:", "#{pane_pid}").stdout.strip()
    return int(shown) if shown.isdigit() else 0


@dataclass(frozen=True)
class Process:
    pid: int
    # Without one, it is a command an agent runs; the agent's own helpers share its terminal.
    has_terminal: bool
    is_frozen: bool


def below(name: str) -> list[Process]:
    """Every process under the one tmux session `name` runs, parents first."""
    top = pane_pid(name)
    listed = subprocess.run(["ps", "-axo", "pid=,ppid=,tty=,stat="], capture_output=True, text=True, check=False).stdout
    children: dict[int, list[Process]] = {}
    for line in listed.splitlines():
        pid, parent, tty, state = line.split(None, 3)
        children.setdefault(int(parent), []).append(Process(int(pid), not tty.startswith("?"), state.startswith("T")))
    found, pending = [], [top] if top else []
    while pending:
        rows = children.get(pending.pop(0), [])
        found += rows
        pending += [row.pid for row in rows]
    return found


def signal_all(processes: list[Process], number: int) -> None:
    for process in processes:
        try:
            os.kill(process.pid, number)
        except (ProcessLookupError, PermissionError):
            pass


def press(name: str, key: str) -> None:
    _tmux("send-keys", "-t", f"={name}:", key)


def screen(name: str, lines: int = 15) -> str:
    output = _tmux("capture-pane", "-p", "-t", f"={name}:").stdout
    return "\n".join([line for line in output.splitlines() if line.strip()][-lines:])


def prompt_answerer(name: str, harness: str) -> Callable[[], None]:
    """Answers, once, the start-up prompt `harness` shows in tmux session `name` before it registers."""
    prompt = STARTUP_PROMPTS.get(harness)
    answered = False

    def answer() -> None:
        nonlocal answered
        if prompt and not answered and prompt[0] in screen(name, lines=40):
            press(name, prompt[1])
            answered = True
    return answer


def _same_dir(left: str, right: str) -> bool:
    return bool(left) and os.path.realpath(left) == os.path.realpath(right)


def other_pane(session: LiveSession, name: str) -> bool:
    """Whether the session's process runs in a tmux session other than `name`: another spawn started it.

    False when it runs in `name` or nothing tells: a session without a process id, or one outside tmux.
    """
    if not session.pid:
        return False
    panes = dict(line.split(" ", 1) for line in _tmux("list-panes", "-a", "-F", "#{pane_pid} #{session_name}")
                 .stdout.splitlines() if " " in line)
    pid = session.pid
    for _ in range(16):
        if str(pid) in panes:
            return panes[str(pid)] != name
        parent = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], check=False, capture_output=True,
                                text=True).stdout.strip()
        if not parent.isdigit() or int(parent) <= 1:
            return False
        pid = int(parent)
    return False


def wait_for(list_sessions: Callable[[], list[LiveSession]], before: set[str], cwd: str, timeout: float,
             alive: Callable[[], bool], poll: float = 1.0, sleep: Callable[[float], None] = time.sleep,
             clock: Callable[[], float] = time.monotonic, on_poll: Callable[[], None] = lambda: None,
             accept: Callable[[LiveSession], bool] = lambda session: True) -> LiveSession | None:
    """The first session that was not running before, works in `cwd` and is accepted; None at timeout or once the pane is gone."""
    deadline = clock() + timeout
    while True:
        for session in list_sessions():
            if session.id not in before and _same_dir(session.cwd, cwd) and accept(session):
                return session
        if clock() >= deadline or not alive():
            return None
        on_poll()
        sleep(poll)


@dataclass
class Spawned:
    tmux: str
    harness: str
    cwd: str
    address: str = ""
    by: str = ""
    started: float = 0.0
    # Session ids of the harness running before the start; None in rows from older spawners.
    before: list[str] | None = None
    # The swarm it works for, started by it or hired into it; empty outside a swarm.
    swarm: str = ""
    lead: bool = False
    # When it was paused, 0 while it is not; and whether it was at work then.
    paused: float = 0.0
    interrupted: bool = False
    # Whether its process is a child of the pane's, so that it can be frozen (see HOLDER).
    held: bool = False
    # The model it was started with; empty for its harness's default.
    model: str = ""
    # Who does its work since its subscription ran out, and whose work it does (see relief.py).
    relieved_by: str = ""
    relieves: str = ""
    # What it was hired to do in its swarm, in a few words.
    role: str = ""
    # How it approves, one of MODES; empty in rows from older spawners.
    mode: str = ""


def registry_path() -> Path:
    return live_home() / "spawned.json"


def _rows() -> dict:
    try:
        return json.loads(registry_path().read_text())
    except (OSError, ValueError):
        return {}


def load_registry() -> dict[str, Spawned]:
    # Rows from other versions carry extra keys; only the known ones are read.
    known, rows = {item.name for item in fields(Spawned)}, _rows()
    return {name: Spawned(**{key: value for key, value in row.items() if key in known})
            for name, row in rows.items() if isinstance(row, dict) and {"tmux", "harness", "cwd"} <= row.keys()}


def give_role(name: str, role: str) -> None:
    """Record what the agent in tmux session `name` was hired to do."""
    if role:
        with changing() as registry:
            if name in registry:
                registry[name].role = " ".join(role.split())[:80]


def save_registry(registry: dict[str, Spawned]) -> None:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".spawned.{os.getpid()}.{threading.get_ident()}.tmp")
    # What a newer version noted about an agent outlives a change made by this one.
    known, rows = {item.name for item in fields(Spawned)}, _rows()
    others = {name: {key: value for key, value in rows[name].items() if key not in known} for name, row in registry.items()
              if isinstance(rows.get(name), dict) and rows[name].get("started") == row.started}
    tmp.write_text(json.dumps({name: {**others.get(name, {}), **vars(row)} for name, row in registry.items()}, indent=1))
    tmp.replace(path)


@contextmanager
def locked(name: str) -> Iterator[None]:
    """The lock file `name` of the live folder, held by this process alone."""
    path = live_home() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def changing() -> Iterator[dict[str, Spawned]]:
    """The registry as it is now, held locked while the caller changes it, then saved.

    Every change goes through here: agents start and stop side by side, and a change made on a
    copy read earlier would undo the others'.
    """
    with locked("spawned.lock"):
        registry = load_registry()
        yield registry
        save_registry(registry)


def record(row: Spawned) -> None:
    with changing() as registry:
        registry[row.tmux] = row


def heir(address: str) -> str:
    """Who gets the messages of the agent at `address` of this machine: whoever took over from it, else itself."""
    rows, seen = {row.address: row for row in load_registry().values() if row.address}, {address}
    while (row := rows.get(address)) and row.relieved_by and row.relieved_by not in seen:
        address = row.relieved_by
        seen.add(address)
    return address


def model_in(args: list[str]) -> str:
    """The model a harness command names; empty when it leaves the choice to the harness."""
    for index, arg in enumerate(args):
        if arg in ("--model", "-m") and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith("--model="):
            return arg.partition("=")[2]
    return ""


def node_of(name: str) -> str:
    """The machine a recorded agent runs on, from its `NODE:session` name; empty for this one."""
    node, sep, _ = name.partition(":")
    return node if sep else ""


def claim_addresses(registry: dict[str, Spawned], sessions: Callable[[str], list[LiveSession]]) -> None:
    """Give each running agent recorded without an address the session it registered after spawn gave up.

    An agent held on a prompt past the timeout registers once someone answers it; it is the
    session spawn did not see before the start, working in its folder and not yet claimed.
    `registry` is brought up to date with the file.
    """
    waiting = [row for row in registry.values() if not row.address and row.before is not None and not node_of(row.tmux)]
    if not any(tmux_taken(row.tmux) for row in waiting):
        return
    with changing() as fresh:
        claimed = {row.address for row in fresh.values() if row.address}
        for row in sorted(fresh.values(), key=lambda row: row.started):
            if row.address or row.before is None or node_of(row.tmux) or not tmux_taken(row.tmux):
                continue
            seen = set(row.before)
            session = next((session for session in sessions(row.harness) if session.id not in seen
                            and session.address not in claimed and _same_dir(session.cwd, row.cwd)
                            and not other_pane(session, row.tmux)), None)
            if session:
                row.address = session.address
                claimed.add(session.address)
        registry.clear()
        registry.update(fresh)


def find(target: str, registry: dict[str, Spawned], resolved: str | None) -> list[Spawned]:
    """Spawned agents matching a tmux session name, an address (resolved from @name or id prefix), or an id prefix."""
    if target in registry:
        return [registry[target]]
    if resolved:
        return [row for row in registry.values() if row.address == resolved]
    query = target.split(":", 1)[-1]
    return [row for row in registry.values()
            if row.address and (row.address == target or row.address.split(":", 1)[-1].startswith(query))]


def stop(row: Spawned) -> bool:
    """Kill the agent's tmux session and forget it; False when the session had already ended.

    A row that is no longer recorded was stopped already: a session of its name now is another agent's.
    """
    with changing() as registry:
        current = registry.get(row.tmux)
        if current is None or current.started != row.started:
            return False
        running = tmux_taken(row.tmux)
        if running:
            if current.paused:
                # A frozen process would not hear that its terminal closed.
                signal_all(below(row.tmux), signal.SIGCONT)
            result = _tmux("kill-session", "-t", f"={row.tmux}")
            if result.returncode:
                raise RuntimeError(f"tmux could not stop {row.tmux}: {result.stderr.strip()}")
        del registry[row.tmux]
    return running


class NotRegistered(RuntimeError):
    """An agent that started but is not a live session yet; `row` stays recorded so it can be stopped."""

    def __init__(self, row: Spawned, timeout: float, running: bool, screen_text: str, where: str = ""):
        self.row, self.running, self.screen = row, running, screen_text
        state = "is still running" if running else "exited"
        login = no_login(row.harness, screen_text)
        super().__init__(f"{row.harness} {state}{where} but did not register within {timeout:g}s"
                         + (f": it has no login{where} ({login})" if login else ""))


class NoTurn(RuntimeError):
    """An agent that registered but cannot take a turn. It was stopped."""


class NoLogin(NoTurn):
    """The reason is its harness's login, missing or refused."""


class NoCredit(NoTurn):
    """The reason is its subscription, which has nothing left."""


# Footer lines a prompt can take; text higher on the screen is conversation.
FOOTER_LINES = 6
_PROMPT = re.compile(r"\besc (?:to (?:cancel|skip|go back|dismiss)|back)\b|\(esc or ", re.IGNORECASE)


# agy's status bar offers Escape during a turn as well as on a question; only a question has a menu to move in.
_AGY_BAR = re.compile(r"^esc to cancel {3,}\S", re.MULTILINE)
_AGY_MENU = re.compile(r"^\s*↑/↓ navigate\b", re.IGNORECASE | re.MULTILINE)


def waits_on_prompt(text: str) -> bool:
    """Whether screen `text` ends on a prompt that Escape refuses, rather than on a turn Escape would interrupt."""
    footer = "\n".join(text.splitlines()[-FOOTER_LINES:])
    return bool(_PROMPT.search(footer)) and not _turn_in(footer)


# The answer of a numbered menu that approves nothing, and a menu on which agy ignores Escape.
_NO = re.compile(r"^\W*(\d)\. No\b", re.MULTILINE)
_NO_ESCAPE = re.compile(r"^\s*(?:Accept this file edit\?|Esc disabled\b)", re.MULTILINE)


def refusal(text: str, again: bool = False) -> str:
    """The key that refuses the question on screen `text`: Escape, or the number of its No where Escape does nothing or did not help."""
    numbers = _NO.findall(text)
    return numbers[-1] if numbers and (again or _NO_ESCAPE.search(text)) else "Escape"


def _turn_in(footer: str) -> bool:
    return bool(_TURN_RUNS.search(footer) or (_AGY_BAR.search(footer) and not _AGY_MENU.search(footer)))


# Per harness: the lines of its own interface that say it has no login, and the command that logs it in.
# Claude Code's status line ends on the notice; Codex shows its sign-in menu instead of a prompt.
NO_LOGIN = {"claude": (re.compile(r"Not logged in · run /login\s*$", re.MULTILINE), "claude auth login"),
            "codex": (re.compile(r"^\s*>?\s*1\. Sign in with ChatGPT\s*$(?s:.*)^\s*>?\s*2\. Sign in with Device Code\s*$",
                                 re.MULTILINE), "codex login --device-auth")}
# Per harness: the line its interface answers a turn with when the service refuses its login. Only the
# status is taken from it: the rest of the line is the service's text, which a message must not carry on.
REFUSED_LOGIN = {"claude": re.compile(r"^\W*(?:Please run /login · )?(API Error: 40[13])\b", re.MULTILINE)}
# Per harness: the line its interface answers a turn with when the service does not offer the asked model.
REFUSED_MODEL = {"claude": re.compile(r"^\W*There's an issue with the selected model \(", re.MULTILINE),
                 "codex": re.compile(r"^\W*The '[^'\n]+' model is not supported\b", re.MULTILINE)}
# How `turn_trouble` words it, for those who must tell it from a login.
MODEL_REFUSED = "was refused its model"
# The variables a harness reads its token from, in the order it prefers them.
LOGIN_VARIABLES = {"claude": ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"), "codex": ("CODEX_ACCESS_TOKEN",),
                   "cursor": ("CURSOR_API_KEY",), "agy": ()}
# Lines at the bottom of a screen that are the harness's interface; a brief shows higher up.
INTERFACE_LINES = 12
# How long a registered agent gets to show that its login works; a machine that just booted is slow.
FIRST_TURN_SECONDS = 30.0
# A turn still running after this long got past its login: a refused one ends at the service's first answer.
ACCEPTED_SECONDS = 6.0
# An interface that shows no notice and stays as it is for this long has ended its turn, or waits for the person.
SETTLED_SECONDS = 3.0
_TURN_RUNS = re.compile(r"\besc to interrupt\b", re.IGNORECASE)


def turn_runs(text: str) -> bool:
    """Whether the interface at the bottom of screen `text` shows a turn that runs."""
    return _turn_in(_interface(text))


def _interface(text: str) -> str:
    return "\n".join([line for line in text.splitlines() if line.strip()][-INTERFACE_LINES:])


def notice(marker: re.Pattern | None, text: str) -> re.Match | None:
    """`marker` in the harness's own interface at the bottom of screen `text`, while no turn runs."""
    return marker.search(_interface(text)) if marker and not turn_runs(text) else None


def no_login(harness: str, text: str) -> str:
    """The command that logs `harness` in when the bottom of screen `text` says it has no login; empty otherwise."""
    marker, command = NO_LOGIN.get(harness, (None, ""))
    return command if notice(marker, text) else ""


def refused_login(harness: str, text: str) -> str:
    """The error status when the bottom of screen `text` shows the service refused the harness's login; empty otherwise."""
    found = notice(REFUSED_LOGIN.get(harness), text)
    return found[1] if found else ""


def refused_model(harness: str, text: str) -> bool:
    """Whether the bottom of screen `text` shows that the service does not offer the agent's model."""
    return bool(notice(REFUSED_MODEL.get(harness), text))


def turn_trouble(harness: str, text: str) -> str:
    """Why the agent whose screen is `text` cannot take a turn, and what cures it; empty when it can."""
    if login := no_login(harness, text):
        return f"{harness} has no login on this machine: log it in with `{login}`"
    if words := refused_login(harness, text):
        return (f"{harness}'s login was refused on this machine ({words}): its token is invalid, expired or revoked. "
                f"Renew it with `{NO_LOGIN[harness][1]}`, or renew the token it reads from "
                f"{' or '.join(LOGIN_VARIABLES[harness])}")
    if refused_model(harness, text):
        return (f"{harness} {MODEL_REFUSED} on this machine: the name is wrong, or this account does not have it. "
                f"`/model` in {harness} lists the names; without `--model`, {harness} uses its default")
    return ""


# How `first_turn_trouble` words an empty subscription, for those who must tell it from a login.
OUT_OF_CREDIT = "is out of credit"


def credit_trouble(harness: str, address: str, text: str) -> str:
    """Why the agent cannot take a turn when its subscription is the reason; recorded for whoever starts the next one."""
    from . import spent, subs
    found = spent.of(harness, address, text)
    if found is None:
        return ""
    if not found.model_only:
        subs.observe(harness, found.until)
    return f"{harness} {OUT_OF_CREDIT} on this machine{subs.until_words(found.until)}"


def first_turn_trouble(name: str, harness: str, address: str = "", wait: float = FIRST_TURN_SECONDS,
                       sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> str:
    """`turn_trouble` of a registered agent once its screen shows one; empty once a turn is seen to work.

    A session registers and takes messages without a working login or model, and answers each with a notice.
    Its first turn shows as running until the service answers, and a machine that just booted draws
    its interface late: only a turn that keeps running counts, or an interface that stays as it is.
    """
    if harness not in NO_LOGIN:
        return ""
    deadline, running_since, settled_since, last = clock() + wait, None, None, ""
    while True:
        text, now = screen(name, lines=40), clock()
        if trouble := turn_trouble(harness, text) or credit_trouble(harness, address, text):
            return trouble
        running = _turn_in(text)
        running_since = (now if running_since is None else running_since) if running else None
        # An empty pane is an interface not drawn yet: nothing can be read from it.
        settled_since = None if running or not text else settled_since if text == last and settled_since is not None else now
        last = text
        if (now >= deadline or (running_since is not None and now - running_since >= ACCEPTED_SECONDS)
                or (settled_since is not None and now - settled_since >= SETTLED_SECONDS)):
            return ""
        sleep(0.5)


def start_agent(harness: str, command: Launch, cwd: str, name: str, timeout: float, by: str = "", swarm_id: str = "",
                exact_name: bool = False, started: float | None = None) -> tuple[Spawned, LiveSession]:
    """Start `command` in tmux, record it for `live stop`, and wait for its live session.

    The tmux session is `name`, numbered when taken unless `exact_name`. `started` is the time the
    row is recorded with: with the name, it tells this agent from a later one of the same name.
    RuntimeError when tmux cannot start it, NotRegistered when it does not register within
    `timeout` seconds, NoTurn when it registers but cannot take a turn, NoLogin when its login is why.
    """
    from . import router
    adapter = router.ADAPTERS[harness]
    before = {session.id for session in adapter.list_sessions()}
    # Started and recorded under one lock: a `live stop` of an older agent of that name never meets this session.
    with changing() as registry:
        if swarm_id and any(row.paused for row in registry.values() if row.swarm == swarm_id):
            raise RuntimeError(f"swarm {swarm_id} is paused: `one-conv live resume {swarm_id} --yes` comes first")
        if exact_name:
            start(name, cwd, command)
        else:
            name = start_free(name, cwd, command)
        # Recorded before registering, so an agent stuck on a prompt can still be stopped by its tmux name.
        row = registry[name] = Spawned(name, harness, cwd, "", by, started or time.time(), sorted(before), swarm_id, held=True,
                                       model=model_in(flags_of(command.argv)), mode=command.mode)

    def claim(session: LiveSession) -> bool:
        """Take the session for this agent, unless an agent started at the same time owns it."""
        if other_pane(session, name):
            return False
        with changing() as registry:
            current = registry.get(name)
            # A `live stop` during the wait removed the row, and the name may be another agent's since.
            if current is None or current.started != row.started:
                return False
            # `claim_addresses` may have given this row its session already.
            if current.address not in ("", session.address):
                return False
            if any(other.address == session.address for key, other in registry.items() if key != name):
                return False
            row.address = session.address
            registry[name] = row
        return True

    session = wait_for(adapter.list_sessions, before, cwd, timeout, lambda: tmux_taken(name),
                       on_poll=prompt_answerer(name, harness), accept=claim)
    if session is None:
        raise NotRegistered(row, timeout, tmux_taken(name), screen(name))
    if trouble := first_turn_trouble(name, harness, session.address):
        stop(row)
        raise (NoTurn if MODEL_REFUSED in trouble else NoCredit if OUT_OF_CREDIT in trouble else NoLogin)(f"{trouble}. The agent was stopped.")
    send_inbox_brief(command, session, adapter.deliver)
    return row, session
