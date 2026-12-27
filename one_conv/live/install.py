"""Install the per-harness pieces live relaying needs, each one checked before it is written.

Claude Code and Codex register the one-conv MCP server through their own CLIs; omp gets an
extension file; Cursor gets its MCP entry, a `stop` hook and an allowlist for the one-conv
tools; agy gets its MCP entry plus
lifecycle hooks in its global customization root. Claude Code also needs
`crossSessionInbound: "accept"`, without which bypass-mode sessions hold relayed messages.
"""

import json
import os
import re
import shlex
import shutil
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import agy, agy_sandbox, claude, cursor, omp, spawn


@dataclass
class Step:
    harness: str
    summary: str
    done: Callable[[], bool]
    apply: Callable[[], None]
    # The harness command the step runs; without it on PATH the step is skipped, not failed.
    cli: str = ""

    def available(self, which=None) -> bool:
        return not self.cli or (which or shutil.which)(self.cli) is not None


def _json_file(path: Path) -> dict:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    # agy creates its `mcp_config.json` empty.
    return json.loads(text) if text.strip() else {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".one-conv.tmp")
    partial.write_text(json.dumps(data, indent=2) + "\n")
    if path.exists():
        partial.chmod(path.stat().st_mode)
    partial.rename(path)


def _system_python() -> str:
    """A python3 outside this process's environment: uv's cached script environments come and go."""
    own = {Path(sys.prefix).absolute(), Path(sys.prefix).resolve()}
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        found = shutil.which("python3", path=folder) if folder else None
        if found and not own & set(Path(found).absolute().parents):
            return found
    return "python3"


_ABSOLUTE_PATH = re.compile(r"/[^\s\"',\[\]]+")


def _canonical(text: str) -> str:
    """`text` with each existing absolute path replaced by its target, so a symlinked launcher still matches."""
    return _ABSOLUTE_PATH.sub(lambda m: os.path.realpath(m.group()) if os.path.exists(m.group()) else m.group(), text)


def _same(found, wanted) -> bool:
    return _canonical(json.dumps(found)) == _canonical(json.dumps(wanted))


def _registered(command: list[str], mcp: list[str]) -> bool:
    """The server exists and its printed command line is the one this checkout would register."""
    try:
        result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        return False
    printed = _canonical(result.stdout)
    return result.returncode == 0 and _canonical(mcp[0]) in printed and _canonical(" ".join(mcp[1:])) in printed


def _replace(remove: list[str], add: list[str]) -> None:
    subprocess.run(remove, check=False, capture_output=True, text=True, timeout=60)
    _run(add)


def _run(command: list[str]) -> None:
    result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise RuntimeError(f"{shlex.join(command)} failed: {result.stderr.strip() or result.stdout.strip()}")


def plan(launcher: list[str]) -> list[Step]:
    """`launcher` is the argv prefix that runs this one-conv checkout."""
    mcp = [*launcher, "mcp"]
    settings = claude.claude_home() / "settings.json"
    cursor_mcp = cursor.cursor_home() / "mcp.json"
    cursor_hooks = cursor.cursor_home() / "hooks.json"
    hook_command = shlex.join([*launcher, "live", "cursor-hook"])
    extension = omp.render_extension(launcher)
    agy_mcp = agy.config_dir() / "mcp_config.json"
    agy_hooks = agy.config_dir() / "hooks.json"
    # The hook runs on every model call, so it starts a plain Python on the stdlib-only module.
    agy_hook = agy.hook_events(agy.hook_command(_system_python(), Path(agy.__file__).with_name("agy_hook.py")))

    def inbound_done():
        return _json_file(settings).get("crossSessionInbound") == "accept"

    def inbound_apply():
        data = _json_file(settings)
        data["crossSessionInbound"] = "accept"
        _write_json(settings, data)

    def extension_done():
        path = omp.extension_path()
        return path.exists() and _canonical(path.read_text()) == _canonical(extension)

    def extension_apply():
        omp.extension_path().parent.mkdir(parents=True, exist_ok=True)
        omp.extension_path().write_text(extension)

    def cursor_mcp_done():
        return _same(_json_file(cursor_mcp).get("mcpServers", {}).get("one-conv"), {"command": mcp[0], "args": mcp[1:]})

    def cursor_mcp_apply():
        data = _json_file(cursor_mcp)
        data.setdefault("mcpServers", {})["one-conv"] = {"command": mcp[0], "args": mcp[1:]}
        _write_json(cursor_mcp, data)

    def hook_entries():
        return _json_file(cursor_hooks).get("hooks", {}).get("stop", [])

    def cursor_hook_done():
        return any(_canonical(entry.get("command", "")) == _canonical(hook_command) for entry in hook_entries())

    def cursor_hook_apply():
        data = _json_file(cursor_hooks)
        data.setdefault("version", 1)
        stops = data.setdefault("hooks", {}).setdefault("stop", [])
        # A reinstall from another checkout path replaces the old relay hook instead of adding a second.
        stops[:] = [entry for entry in stops if "live cursor-hook" not in entry.get("command", "")]
        stops.append({"command": hook_command})
        _write_json(cursor_hooks, data)

    cursor_cli = cursor.cursor_home() / "cli-config.json"
    # The `agent` CLI has no per-launch tool approval, so spawned and hand-started chats share this allowlist.
    cursor_tools = [f"Mcp(one-conv:{tool})" for tool in spawn.TOOLS]

    def cursor_tools_done():
        allowed = _json_file(cursor_cli).get("permissions", {}).get("allow", [])
        return all(tool in allowed for tool in cursor_tools)

    def cursor_tools_apply():
        data = _json_file(cursor_cli)
        allowed = data.setdefault("permissions", {}).setdefault("allow", [])
        allowed.extend(tool for tool in cursor_tools if tool not in allowed)
        _write_json(cursor_cli, data)

    def agy_mcp_done():
        return _same(_json_file(agy_mcp).get("mcpServers", {}).get("one-conv"), {"command": mcp[0], "args": mcp[1:]})

    def agy_mcp_apply():
        data = _json_file(agy_mcp)
        data.setdefault("mcpServers", {})["one-conv"] = {"command": mcp[0], "args": mcp[1:]}
        _write_json(agy_mcp, data)

    def agy_hooks_done():
        return _same(_json_file(agy_hooks).get(agy.HOOK_NAME), agy_hook)

    def agy_hooks_apply():
        data = _json_file(agy_hooks)
        # A named entry: a reinstall from another checkout replaces it instead of adding a second.
        data[agy.HOOK_NAME] = agy_hook
        _write_json(agy_hooks, data)

    return [
        Step("claude", "register the one-conv MCP server (user scope)",
             lambda: _registered(["claude", "mcp", "get", "one-conv"], mcp),
             lambda: _replace(["claude", "mcp", "remove", "--scope", "user", "one-conv"],
                              ["claude", "mcp", "add", "--scope", "user", "one-conv", "--", *mcp]), cli="claude"),
        Step("claude", f'set "crossSessionInbound": "accept" in {settings}; any local process running as '
             "you can then inject user turns into every Claude Code session, including bypass ones",
             inbound_done, inbound_apply),
        Step("codex", "register the one-conv MCP server",
             lambda: _registered(["codex", "mcp", "get", "one-conv"], mcp),
             lambda: _replace(["codex", "mcp", "remove", "one-conv"],
                              ["codex", "mcp", "add", "one-conv", "--", *mcp]), cli="codex"),
        Step("omp", f"write the relay extension {omp.extension_path()}", extension_done, extension_apply),
        Step("cursor", f"add the one-conv MCP server to {cursor_mcp}", cursor_mcp_done, cursor_mcp_apply),
        Step("cursor", f"add the relay stop hook to {cursor_hooks}", cursor_hook_done, cursor_hook_apply),
        Step("cursor", f"allow the one-conv tools without a prompt in {cursor_cli}", cursor_tools_done,
             cursor_tools_apply),
        Step("agy", f"add the one-conv MCP server to {agy_mcp}", agy_mcp_done, agy_mcp_apply),
        Step("agy", f"add the relay lifecycle hooks to {agy_hooks}", agy_hooks_done, agy_hooks_apply),
        *([Step("agy", f"let agy start its sandbox, without which it asks before every command, in {agy_sandbox.PROFILE}",
                agy_sandbox.allowed, agy_sandbox.allow, cli="agy")] if agy_sandbox.restricted() else []),
    ]
