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
so `live stop` can end it later and refuses to touch sessions it did not start.
"""

import json
import os
import re
import shlex
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, fields
from pathlib import Path

from . import agy
from .model import LiveSession, live_home

SPAWNABLE = ("claude", "codex", "cursor", "omp", "agy")
# The tools an agent needs to report, ask, follow its peers and share notes; the cloud account tools stay gated.
TOOLS = ("send_message", "set_name", "list_live_sessions", "read_conversation", "search_conversations",
         "pack_conversations", "find_conversations", "board_topics", "board_read", "board_post", "board_search")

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


def launch(harness: str, brief: str, cwd: str, extra: list[str], mode: str = "ask") -> Launch:
    """The harness command that opens an interactive session on `brief`."""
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
        argv, env = agy.launch_command([*extra, "--prompt-interactive", brief])
        return Launch(argv, {agy.TOKEN_ENV: env[agy.TOKEN_ENV]})
    raise ValueError(f"cannot spawn {harness!r}")


def with_reply_path(brief: str, sender: LiveSession | None) -> str:
    """The brief, headed by who started the agent and where its reports go."""
    if sender is None or sender.id.startswith("?"):
        return brief
    return (f"You were started by {sender.address} with `one-conv live spawn`. Send your reports and "
            f"questions with the one-conv `send_message` tool to `{sender.address}`.\n\n{brief}")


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


def start(name: str, cwd: str, command: Launch) -> None:
    if command.argv[0] == "claude":
        prepare_claude(cwd)
    env_flags = [part for key, value in command.env.items() for part in ("-e", f"{key}={value}")]
    # Several arguments after the options make tmux exec the command without a shell, so the brief needs no quoting.
    result = _tmux("new-session", "-d", "-s", name, "-c", cwd, *env_flags, "--", *command.argv)
    if result.returncode:
        raise RuntimeError(f"tmux could not start {shlex.join(command.argv[:1])}: {result.stderr.strip()}")


def start_detached(name: str, argv: list[str]) -> None:
    """Run a helper that is not an agent in tmux session `name`, on this process's PATH and live folder."""
    # A tmux session gets the tmux server's environment, not this process's.
    env = [part for key in ("PATH", "ONE_CONV_LIVE_DIR") if key in os.environ for part in ("-e", f"{key}={os.environ[key]}")]
    result = _tmux("new-session", "-d", "-s", name, *env, "--", *argv)
    if result.returncode:
        raise RuntimeError(f"tmux could not start {name}: {result.stderr.strip()}")


def attached(name: str) -> bool:
    """Whether a terminal shows tmux session `name` now."""
    return _tmux("display-message", "-p", "-t", f"={name}:", "#{session_attached}").stdout.strip() not in ("", "0")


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


def wait_for(list_sessions: Callable[[], list[LiveSession]], before: set[str], cwd: str, timeout: float,
             alive: Callable[[], bool], poll: float = 1.0, sleep: Callable[[float], None] = time.sleep,
             clock: Callable[[], float] = time.monotonic,
             on_poll: Callable[[], None] = lambda: None) -> LiveSession | None:
    """The first session that was not running before and works in `cwd`; None at timeout or once the pane is gone."""
    deadline = clock() + timeout
    while True:
        for session in list_sessions():
            if session.id not in before and _same_dir(session.cwd, cwd):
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


def registry_path() -> Path:
    return live_home() / "spawned.json"


def load_registry() -> dict[str, Spawned]:
    try:
        rows = json.loads(registry_path().read_text())
    except (OSError, ValueError):
        return {}
    # Rows from older spawners carry extra keys (`attach`, `active_at`); only the known ones are read.
    known = {item.name for item in fields(Spawned)}
    return {name: Spawned(**{key: value for key, value in row.items() if key in known})
            for name, row in rows.items() if isinstance(row, dict) and {"tmux", "harness", "cwd"} <= row.keys()}


def save_registry(registry: dict[str, Spawned]) -> None:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({name: vars(row) for name, row in registry.items()}, indent=1))
    tmp.replace(path)


def record(row: Spawned) -> None:
    registry = load_registry()
    registry[row.tmux] = row
    save_registry(registry)


def claim_addresses(registry: dict[str, Spawned], sessions: Callable[[str], list[LiveSession]]) -> None:
    """Give each running agent recorded without an address the session it registered after spawn gave up.

    An agent held on a prompt past the timeout registers once someone answers it; it is the
    session spawn did not see before the start, working in its folder and not yet claimed.
    """
    claimed = {row.address for row in registry.values() if row.address}
    changed = False
    for row in sorted(registry.values(), key=lambda row: row.started):
        if row.address or row.before is None or not tmux_taken(row.tmux):
            continue
        seen = set(row.before)
        session = next((session for session in sessions(row.harness) if session.id not in seen
                        and session.address not in claimed and _same_dir(session.cwd, row.cwd)), None)
        if session:
            row.address = session.address
            claimed.add(session.address)
            changed = True
    if changed:
        save_registry(registry)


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
    """Kill the agent's tmux session and forget it; False when the session had already ended."""
    running = tmux_taken(row.tmux)
    if running:
        result = _tmux("kill-session", "-t", f"={row.tmux}")
        if result.returncode:
            raise RuntimeError(f"tmux could not stop {row.tmux}: {result.stderr.strip()}")
    registry = load_registry()
    registry.pop(row.tmux, None)
    save_registry(registry)
    return running
