"""Claude Code: sessions register in `~/.claude/sessions/<pid>.json` and read an inbox socket.

A JSON line `{"type": "user", "message": {...}}` written to the session's
`messagingSocketPath` is queued as a user turn, and starts one when the session is idle.
"""

import json
import os
import re
import socket
import time
import uuid
from pathlib import Path

from .model import LiveSession, is_session_id, pid_alive


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude")))


def _record(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("sessionId") else None


# Per transcript: bytes already scanned, and the latest /rename and generated titles seen in them.
_titles: dict[Path, tuple[int, str, str]] = {}


def transcript(session_id: str, cwd: str) -> Path:
    """Claude Code names a project folder after its cwd with every other character turned into a dash."""
    return claude_home() / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd) / f"{session_id}.jsonl"


def session_title(session_id: str, cwd: str) -> str:
    """The name Claude Code shows for a session: its /rename title, else the title it generated.

    Transcripts grow to megabytes and are read at every publication, so only the bytes
    appended since the last read are scanned.
    """
    path = transcript(session_id, cwd)
    offset, custom, generated = _titles.get(path, (0, "", ""))
    try:
        with path.open("rb") as handle:
            if handle.seek(0, os.SEEK_END) < offset:
                offset, custom, generated = 0, "", ""
            handle.seek(offset)
            chunk = handle.read()
    except OSError:
        return ""
    # A line still being written waits for the next read.
    complete = chunk[:chunk.rfind(b"\n") + 1]
    for line in complete.splitlines():
        if b'"custom-title"' not in line and b'"ai-title"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") == "custom-title" and isinstance(entry.get("customTitle"), str):
            custom = entry["customTitle"].strip()
        elif entry.get("type") == "ai-title" and isinstance(entry.get("aiTitle"), str):
            generated = entry["aiTitle"].strip()
    _titles[path] = (offset + len(complete), custom, generated)
    return custom or generated


def headless(data: dict) -> bool:
    """A `claude -p` run or an Agent SDK program: it ends with its task, so nobody can converse with it."""
    return str(data.get("entrypoint") or "").startswith("sdk")


def list_sessions() -> list[LiveSession]:
    """One entry per session id: two processes resuming the same session are one address, the latest active.

    Headless runs are left out: they are tasks, not sessions anyone has open.
    """
    records: dict[str, dict] = {}
    for path in sorted((claude_home() / "sessions").glob("*.json")):
        data = _record(path)
        if not data or not pid_alive(data.get("pid")) or headless(data):
            continue
        kept = records.get(data["sessionId"])
        if kept is None or (data.get("updatedAt") or 0) > (kept.get("updatedAt") or 0):
            records[data["sessionId"]] = data
    sessions = []
    for data in records.values():
        socket_path = data.get("messagingSocketPath") or ""
        sessions.append(LiveSession(
            "claude", data["sessionId"], data.get("cwd", ""),
            session_title(data["sessionId"], data.get("cwd", "")) or data.get("name", ""),
            data.get("status", ""), data.get("pid"),
            "socket" if socket_path and Path(socket_path).exists() else "none", socket_path))
    return sessions


# Status of a session whose transcript exists but no process runs it (a background job between turns).
NOT_RUNNING = "not running"


def stored_transcript(session_id: str) -> Path | None:
    """The transcript of a session in any project folder, or None when this machine has none."""
    if not is_session_id(session_id):
        return None
    return next((p for p in sorted((claude_home() / "projects").glob(f"*/{session_id}.jsonl")) if p.is_file()), None)


def _transcript_cwd(path: Path) -> str:
    """The cwd the first transcript lines record; Claude Code stamps it on every message."""
    try:
        with path.open("rb") as handle:
            for _ in range(50):
                line = handle.readline()
                if not line:
                    break
                try:
                    cwd = json.loads(line).get("cwd")
                except (ValueError, AttributeError):
                    continue
                if isinstance(cwd, str) and cwd:
                    return cwd
    except OSError:
        pass
    return ""


def stored_session(session_id: str) -> LiveSession | None:
    """A session no process runs: a message for it waits in held.py until it runs again."""
    path = stored_transcript(session_id)
    if path is None:
        return None
    cwd = _transcript_cwd(path)
    return LiveSession("claude", session_id, cwd, session_title(session_id, cwd) if cwd else "", NOT_RUNNING, None,
                       "held until it runs again")


def session_for_pid(pid: int) -> LiveSession | None:
    data = _record(claude_home() / "sessions" / f"{pid}.json")
    if not data:
        return None
    return LiveSession("claude", data["sessionId"], data.get("cwd", ""), data.get("name", ""),
                       data.get("status", ""), pid, "socket", data.get("messagingSocketPath") or "")


# A Bash call's transcript line is written just before its shell starts: older files hold none in flight.
RECENT_SECONDS = 600
TAIL_BYTES = 1 << 20


def _squash(text: str) -> str:
    """`text` without quoting, escapes and whitespace, so a command matches the shell line that evals it."""
    return re.sub(r"[\s'\"\\]", "", text.replace("\\012", ""))


def pending_commands(lines: list[bytes]) -> list[str]:
    """Commands of the Bash tool calls in `lines` that have no result yet."""
    calls: dict[str, str] = {}
    for line in lines:
        try:
            content = json.loads(line).get("message", {}).get("content")
        except (ValueError, AttributeError):
            continue
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                command = (block.get("input") or {}).get("command")
                if isinstance(command, str):
                    calls[block.get("id")] = command
            elif block.get("type") == "tool_result":
                calls.pop(block.get("tool_use_id"), None)
    return list(calls.values())


def _tail(path: Path) -> list[bytes]:
    with path.open("rb") as handle:
        handle.seek(max(0, handle.seek(0, os.SEEK_END) - TAIL_BYTES))
        return handle.read().splitlines()


def subagent_running(session: LiveSession, shell_line: str, now: float | None = None) -> str | None:
    """The subagent id whose in-flight Bash call is `shell_line`; None when it is the main conversation's.

    Subagents share their parent's process and environment; only the transcript holding
    the pending call tells them apart. The longest matching command wins, the main
    conversation on a tie, and no match counts as the main conversation.
    """
    main = transcript(session.id, session.cwd)
    shell = _squash(shell_line)
    cutoff = (time.time() if now is None else now) - RECENT_SECONDS
    best, owner = 0, None
    for path in [main, *sorted((main.parent / session.id / "subagents").glob("agent-*.jsonl"))]:
        try:
            if path.stat().st_mtime < cutoff:
                continue
            commands = pending_commands(_tail(path))
        except OSError:
            continue
        for command in commands:
            squashed = _squash(command)
            if len(squashed) > best and squashed in shell:
                best, owner = len(squashed), None if path == main else path.stem.removeprefix("agent-")
    return owner


def deliver(session: LiveSession, text: str) -> str:
    if not session.endpoint:
        raise RuntimeError(f"{session.address} has no messaging socket (Claude Code too old?)")
    frame = {"type": "user", "msg_id": uuid.uuid4().hex, "message": {"role": "user", "content": text}}
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(5)
        connection.connect(session.endpoint)
        connection.sendall((json.dumps(frame) + "\n").encode())
    return "delivered"
