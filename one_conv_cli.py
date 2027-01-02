#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "click==8.3.3",
#     "curl_cffi==0.13.0",
#     "pycryptodome==3.23.0",
#     "mcp==2.2.0",
#     "websockets==17.2",
#     "numpy==2.5.4",
#     "backports.zstd==1.8.0; python_version < '3.14'",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""Read your own local Claude Code / Codex CLI / Cursor / Oh My Pi / Antigravity CLI conversation history.

Claude Code writes every session to `~/.claude/projects/<cwd-encoded>/<uuid>.jsonl`
— one JSON-lines file per session, in (roughly) the Anthropic Messages API shape:
each line is an event with a `type` (`user` / `assistant` / bookkeeping types like
`mode`, `file-history-snapshot`, `attachment`), and `message.content` is either a
plain string or a list of content blocks (`text`, `thinking`, `tool_use`,
`tool_result`). This is the personal-history counterpart to the iMessage/WhatsApp/
Slack/Telegram readers.

Same shape as Slack, one level up: a project (the directory you ran an agent
in) is a channel, and a session IS a thread — an anchor message (its first
turn) plus every turn tied to it. So the command set mirrors Slack's exactly,
across all four sources at once:

* **Four sources, one model.** Claude Code writes
  `~/.claude/projects/<cwd-encoded>/<uuid>.jsonl` (Anthropic Messages API
  shape). Codex CLI writes `~/.codex/sessions/<Y>/<m>/<d>/rollout-*.jsonl` +
  `~/.codex/archived_sessions/*.jsonl`, compressed to `.jsonl.zst` once a week
  old (OpenAI Responses-API shape: `message`/
  `reasoning`/`function_call`/`function_call_output` items, plus narrated
  `event_msg` lines). Cursor stores everything in SQLite —
  `~/Library/Application Support/Cursor/User/globalStorage/state.vscdb`, a
  `composerHeaders` table (one row per chat, with a *real* stored title and
  unread flag — the only one of the three that has either) and a
  `cursorDiskKV` blob table keyed by `composerData:<id>` (the thread's bubble
  order) and `bubbleId:<composerId>:<bubbleId>` (each bubble's text). Oh My Pi
  writes `~/.omp/agent/sessions/<cwd-encoded>/<timestamp>_<uuid>.jsonl`
  (override with `$OMP_HOME`); cwd/id/title live on the `session` event, so
  this CLI groups by that recorded cwd the way Codex does. The Antigravity
  CLI (agy) writes `~/.gemini/antigravity-cli/brain/<id>/.system_generated/
  logs/transcript_full.jsonl`, one step per line, and keeps each
  conversation's title and workspace in its `conversation_summaries.db`
  index (override with `$ONE_CONV_AGY_HOME`). Every backend
  normalizes into the same `Turn(ts, role, blocks)` shape, so
  rendering/cleaning/search all work identically regardless of source.
* **The directory name is not the source of truth for the project path**
  (Claude Code, and Cursor's workspace hash). Claude Code encodes the cwd by
  replacing path separators (and dots) with `-`, lossy on its own (a real dash
  in a folder name is indistinguishable from an encoded slash) — every event
  line carries the *actual* `cwd` instead, so that's what gets reconciled
  against the directory name. Cursor's workspace id resolves to a real path
  via that workspace's own `workspace.json`. Codex just stores the real `cwd`
  directly per session (no project-level bucketing at all — sessions across
  all projects share one date-tree, so this CLI groups them by cwd itself).
* `chats` lists projects/channels across every source (most recently active
  first, tagged). `read` mirrors Slack's `read <channel>`: bare, it lists
  every thread's anchor (the channel's top-level view); `--expand` inlines
  every thread's full content, like `--expand-thread`. `thread <query>`
  mirrors Slack's `thread <channel> <ts>`: reads exactly one thread in full
  (defaults to the most recent; `--nth`/`--session` to pick another). `search`
  full-text-searches across everything; `find` locates a thread by its
  derived title (name) across every project. `--source claude|codex|cursor|omp|agy`
  scopes any of these to one backend. `fork`/`send` hand off to a real
  `claude --resume [--fork-session]` process to continue a past Claude Code
  thread live or headlessly — Claude-only for now (Codex has an analogous
  `codex exec resume`, but no fork; Cursor has no CLI at all). `port` goes
  cross-provider: it seeds a **brand-new** session with a different provider
  (`--into claude|codex`) using the source thread's rendered transcript as
  the opening prompt, since no provider can literally resume another's
  session format — Cursor and Oh My Pi can only ever be a `--source` for this, never a
  target, as it has no CLI to seed a chat with a prompt at all.

Reading is entirely local and read-only — each tool owns its own files and
nothing here mutates them (Cursor's `state.vscdb` is opened via a read-only
`mode=ro` URI connection rather than a snapshot copy, since the live database
is 1GB+; SQLite's own WAL-reader consistency guarantees mean a live Cursor
instance writing to it is never disturbed). `fork`, `send`, and `port` are
the commands that act: they shell out to the `claude`/`codex` binaries
themselves (a real write/launch action), and all three default to a dry-run
like the personal-messaging CLIs' `send` commands do.
"""

from __future__ import annotations

import glob
import hashlib
import hmac
import json
import logging
import math
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import click

if sys.platform == "win32":
    # Windows consoles default to a legacy codepage (cp1252); transcripts are
    # UTF-8, so accented text otherwise mojibakes or raises UnicodeEncodeError.
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")

logging.basicConfig(
    level=logging.WARNING, format="%(levelname)s: %(message)s", stream=sys.stderr
)
log = logging.getLogger("one-conv")

CLOUD_SOURCES = ("claude-chat", "codex-cloud", "cowork-cloud", "claude-code-cloud")
# Cloud sources saved with claude.ai content blocks, so tool and thinking blocks render like a chat's.
CLAUDE_BLOCK_SOURCES = ("claude-chat", "cowork-cloud", "claude-code-cloud")
SOURCES = ("claude", "codex", "cursor", "cursor-cli", "omp", "agy", "chatgpt", "corpus", *CLOUD_SOURCES)

# Resolve the checkout behind the launcher symlink for the shared provider package.
_PACKAGE_ROOT = Path(__file__).resolve().parent
if str(_PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(_PACKAGE_ROOT))

from one_conv import rollout  # noqa: E402

CLAUDE_HOME = Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude")))
PROJECTS_DIR = CLAUDE_HOME / "projects"

CODEX_HOME = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
CODEX_SESSION_DIRS = [CODEX_HOME / "sessions", CODEX_HOME / "archived_sessions"]

if sys.platform == "darwin":
    _cursor_default = Path.home() / "Library" / "Application Support" / "Cursor" / "User"
elif sys.platform.startswith("linux"):
    _cursor_default = Path.home() / ".config" / "Cursor" / "User"
else:
    _cursor_default = Path(os.environ.get("APPDATA", str(Path.home()))) / "Cursor" / "User"
CURSOR_USER_DIR = Path(os.environ.get("CURSOR_USER_DIR", str(_cursor_default)))
CURSOR_GLOBAL_DB = CURSOR_USER_DIR / "globalStorage" / "state.vscdb"
CURSOR_WORKSPACE_STORAGE = CURSOR_USER_DIR / "workspaceStorage"

# This tool's own bookkeeping — deliberately NOT under ~/.claude, since Claude
# Code owns that directory and this CLI never writes into it. Claude Code and
# Codex have no concept of read/unread; Cursor does (its own composerHeaders
# flag, read directly — never written to by this tool). This file tracks
# Claude Code, Codex, Oh My Pi and agy threads.
def _default_state_dir() -> Path:
    override = os.environ.get("ONE_CONV_STATE_DIR") or os.environ.get("AGENT_CONV_STATE_DIR")
    if override:
        return Path(override)
    legacy = Path.home() / ".config" / "agent-conv-cli"
    try:
        if legacy.exists():
            return legacy
    except OSError:
        pass
    return Path.home() / ".config" / "one-conv-cli"


STATE_DIR = _default_state_dir()
READ_STATE_FILE = STATE_DIR / "read-state.json"

_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_TASK_NOTIFICATION_RE = re.compile(r"<task-notification>.*?</task-notification>", re.DOTALL)
_COMMAND_WRAPPER_RE = re.compile(
    r"<command-message>.*?</command-message>\s*<command-name>(.*?)</command-name>",
    re.DOTALL,
)


# ---------------------------------------------------------------------------
# Reading transcripts
# ---------------------------------------------------------------------------


@dataclass
class Turn:
    ts: str  # ISO 8601, as stored
    role: str  # "user" | "assistant"
    blocks: list[dict] = field(default_factory=list)


@dataclass
class ProjectHandle:
    """A channel — one real project directory, from one source."""

    source: str  # "claude" | "codex" | "cursor"
    cwd: str
    key: str  # opaque, backend-specific: re-fetches this project's sessions


@dataclass
class SessionHandle:
    """A thread — one conversation, from one source. Backends fill in only
    the locator field(s) they need (`path` for claude/codex; `composer_id`
    for cursor) and leave the rest at their default."""

    source: str
    uuid: str  # display id: session uuid (claude/codex) or composerId (cursor)
    project_cwd: str
    mtime: float = 0.0  # last-activity epoch, for sorting/unread
    path: Path | None = None
    composer_id: str | None = None
    unread_native: bool | None = None  # cursor's own hasUnreadMessages flag
    title_hint: str | None = None  # cursor stores a real title; others derive one
    archive: dict | None = None  # remote locator and summary; source remains the provider


def _session_files(project_dir: Path) -> list[Path]:
    """This project's session transcripts, most recently modified first."""
    return sorted(
        (p for p in project_dir.glob("*.jsonl") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def _iter_project_dirs():
    if not PROJECTS_DIR.is_dir():
        raise click.ClickException(
            f"{PROJECTS_DIR} not found — is this a machine with Claude Code history?"
        )
    for entry in PROJECTS_DIR.iterdir():
        if entry.is_dir() and _session_files(entry):
            yield entry


def _normalize_content(content) -> list[dict]:
    """`message.content` is either a bare string or a list of content blocks."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


def _iter_turns(path: Path, include_subagents: bool = False):
    """Yield Turn objects for the real conversation (user/assistant) events.

    Bookkeeping line types (`mode`, `file-history-snapshot`, `attachment`, ...)
    and, by default, subagent/sidechain branches are skipped.
    """
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") not in ("user", "assistant"):
                continue
            if event.get("isSidechain") and not include_subagents:
                continue
            message = event.get("message") or {}
            role = message.get("role") or event.get("type")
            blocks = _normalize_content(message.get("content"))
            if not blocks:
                continue
            yield Turn(ts=event.get("timestamp", ""), role=role, blocks=blocks)


def _claude_session_tokens(path: Path) -> int | None:
    """Input + output tokens summed across this session's assistant turns
    (including subagents — real usage incurred regardless of how it's
    rendered). Deliberately excludes `cache_read`/`cache_creation`: with
    prompt caching, a long session's later turns each re-read nearly its
    whole (ever-growing) context from cache, so summing cache fields across
    turns scales with turns × context-size and balloons into the hundreds of
    millions for long sessions — not a meaningful measure of how much was
    actually exchanged. input/output alone tracks that instead."""
    total = 0
    found = False
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") != "assistant":
                continue
            usage = (event.get("message") or {}).get("usage")
            if not usage:
                continue
            found = True
            total += usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
    return total if found else None


def _session_cwd(path: Path) -> str | None:
    """The working directory this session *started* in (its first recorded
    `cwd`). A single session can `cd` around afterwards — later events carry
    whatever the shell's cwd was at that point, not the session's identity —
    so this intentionally only looks at the first line that has one."""
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            cwd = event.get("cwd")
            if cwd:
                return cwd
    return None


def _encode_path(cwd: str) -> str:
    """Reproduce Claude Code's lossy directory-name encoding for a cwd (every
    character other than an ASCII letter or digit becomes `-`, so `/`, `.`,
    `@`, spaces and `_` alike), so a candidate cwd can be checked against a
    real project-directory name on disk."""
    return re.sub(r"[^a-zA-Z0-9]", "-", cwd)


def _project_cwd(project_dir: Path) -> str:
    """The cwd that identifies this project directory.

    A session's *first* `cwd` isn't reliable for this: a session can start in
    a parent repo and only `cd` into e.g. a git worktree afterwards (seen in
    practice — Claude Code still files it under the worktree's encoded
    directory name). So instead this scans the `cwd` values actually seen
    across the project's files and picks whichever one re-encodes to exactly
    this directory's name — the one Claude Code itself used to name it.
    Falls back to the newest file's first cwd, then the raw directory name.
    """
    files = _session_files(project_dir)
    fallback = None
    for path in files:
        with path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                cwd = event.get("cwd")
                if not cwd:
                    continue
                if fallback is None:
                    fallback = cwd
                if _encode_path(cwd) == project_dir.name:
                    return cwd
    return fallback or project_dir.name


def _claude_iter_projects():
    for d in _iter_project_dirs():
        yield ProjectHandle(source="claude", cwd=_project_cwd(d), key=str(d))


def _claude_project_sessions(project: ProjectHandle) -> list[SessionHandle]:
    return [
        SessionHandle(
            source="claude",
            uuid=f.stem,
            project_cwd=project.cwd,
            path=f,
            mtime=f.stat().st_mtime,
        )
        for f in _session_files(Path(project.key))
    ]


# ---------------------------------------------------------------------------
# Rendering (shared by all four backends — every backend normalizes into
# the same Turn(ts, role, blocks) shape, using the same block vocabulary:
# {"type": "text"|"thinking"|"tool_use"|"tool_result", ...})
# ---------------------------------------------------------------------------


def _clean_text(text: str) -> str:
    """Strip noise not meaningful to a human reader of the transcript."""
    text = _SYSTEM_REMINDER_RE.sub("", text)
    text = _TASK_NOTIFICATION_RE.sub("", text)
    text = _COMMAND_WRAPPER_RE.sub(lambda m: m.group(1), text)
    return text.strip()


# A session read to take it over needs every action whole; only a long tool output is cut, in its middle,
# keeping its start and its end (where errors land).
TOOL_RESULT_CHARS = 4000


def _tool_summary(block: dict) -> str:
    return f"→ {block.get('name', '?')}({json.dumps(block.get('input', {}), ensure_ascii=False)})"


def _tool_result_summary(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, list):
        text = "\n".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("text")
        )
    else:
        text = str(content or "")
    text = text.strip()
    if len(text) > TOOL_RESULT_CHARS:
        half = TOOL_RESULT_CHARS // 2
        text = f"{text[:half]}\n[… {len(text) - 2 * half} characters cut …]\n{text[-half:]}"
    return f"← {text}"


def _render_turn(turn: Turn, raw: bool) -> str | None:
    """One display line (or None if nothing worth showing).

    In compact mode (raw=False) a turn that was pure tool-calling / a bare
    tool_result round-trip carries no prose at all — it's dropped entirely
    rather than shown as a placeholder.
    """
    parts: list[str] = []
    for block in turn.blocks:
        bt = block.get("type")
        if bt == "text":
            cleaned = _clean_text(block.get("text", ""))
            if cleaned:
                parts.append(cleaned)
        elif bt == "thinking" and raw:
            thinking = block.get("thinking", "").strip()
            if thinking:
                parts.append(f"[thinking] {thinking}")
        elif bt == "tool_use" and raw:
            parts.append(_tool_summary(block))
        elif bt == "tool_result" and raw:
            parts.append(_tool_result_summary(block))
    if not parts:
        return None
    return "\n".join(parts)


def _is_command_wrapper_turn(turn: Turn) -> bool:
    """A user turn whose text is (or contains) the `<command-message>...
    <command-name>...` wrapper — the "/name" trigger, before Claude Code's
    separate follow-up turn expands it into the full command body."""
    return turn.role == "user" and any(
        b.get("type") == "text" and _COMMAND_WRAPPER_RE.search(b.get("text", ""))
        for b in turn.blocks
    )


def _drop_tool_injected_followups(turns: list[Turn]) -> list[Turn]:
    """Drop a "user" turn that is really injected content, not human input.

    Two distinct cases produce this, both a bare-text `user` turn immediately
    following another `user` turn with no assistant turn in between — never
    something a human typed, since a real reply always follows an assistant
    turn:

    1. **A tool's injected payload.** Some tools (Skill is the main one)
       reply with a short `tool_result` ack *and then a separate, later*
       `user` turn carrying the tool's actual payload as plain text (e.g. a
       whole SKILL.md body) — genuine API replies from a tool always live
       inside the `tool_result` block itself.
    2. **A slash command's expansion.** Typing e.g. `/deploy-checklist` sends
       one `user` turn with just the `<command-message>/<command-name>`
       wrapper (cleaned to `/deploy-checklist` by `_clean_text`), then Claude Code
       appends a second `user` turn with the command file's *entire expanded
       body* substituted in — the actual prompt sent to the model, not
       something the human typed or would want to see again.

    Only applies in compact mode; --raw keeps everything.
    """
    filtered: list[Turn] = []
    last_tool_names: set[str] = set()
    prev_role: str | None = None
    prev_was_command_wrapper = False
    for t in turns:
        is_bare_text = all(b.get("type") == "text" for b in t.blocks)
        is_synthetic_followup = (
            t.role == "user"
            and prev_role == "user"
            and is_bare_text
            and ("Skill" in last_tool_names or prev_was_command_wrapper)
        )
        if is_synthetic_followup:
            prev_role = t.role
            prev_was_command_wrapper = False
            continue
        if t.role == "assistant":
            last_tool_names = {
                b.get("name") for b in t.blocks if b.get("type") == "tool_use"
            }
        prev_was_command_wrapper = _is_command_wrapper_turn(t)
        filtered.append(t)
        prev_role = t.role
    return filtered


def _local_ts(iso_ts: str) -> str:
    if not iso_ts:
        return "?"
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    except ValueError:
        return iso_ts
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


def _format_tokens(n: int | None) -> str:
    if n is None:
        return "?"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _session_title(path: Path, max_len: int = 100) -> str:
    """First substantive thing the user said, as a stand-in for a chat title —
    Claude Code doesn't store one."""
    for turn in _iter_turns(path):
        if turn.role != "user":
            continue
        rendered = _render_turn(turn, raw=False)
        if rendered:
            title = rendered.replace("\n", " ").strip()
            return title[: max_len - 1] + "…" if len(title) > max_len else title
    return "(untitled session)"


# ---------------------------------------------------------------------------
# Codex CLI backend
#
# ~/.codex/sessions/<Y>/<m>/<d>/rollout-*.jsonl[.zst] and ~/.codex/archived_sessions/
# — OpenAI Responses-API shape, not bucketed by project at all (every session
# from every project shares one date-tree), so this backend groups sessions by
# their own recorded cwd itself, cached per process since that requires
# reading every file at least once.
# ---------------------------------------------------------------------------

_AGENTS_MD_PREFIX = "# AGENTS.md instructions for "
_codex_project_cache: dict[str, list[tuple[Path, dict, float]]] | None = None


def _codex_all_session_files() -> list[Path]:
    files: list[Path] = []
    for d in CODEX_SESSION_DIRS:
        if d.is_dir():
            files.extend(p for p in rollout.find(d) if p.is_file())
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


@contextmanager
def _up_to_damage(path: Path):
    """Ends the reading of a transcript at its damage: one bad file must not hide the other sessions."""
    try:
        yield
    except OSError as error:
        log.warning("%s: %s", path.name, error)


def _codex_session_meta(path: Path) -> dict:
    """The `session_meta` line — always first in practice, but this scans a
    few lines defensively. Gives `cwd` and the real `session_id` (the rollout
    filename's UUID, redundantly, but session_meta is the authoritative
    source rather than parsing the filename)."""
    with _up_to_damage(path), rollout.open_transcript(path) as f:
        for i, line in enumerate(f):
            if i > 5:
                break
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "session_meta":
                payload = event.get("payload") or {}
                return {"cwd": payload.get("cwd"), "session_id": payload.get("session_id")}
    return {}


def _codex_projects_map() -> dict[str, list[tuple[Path, dict, float]]]:
    global _codex_project_cache
    if _codex_project_cache is None:
        by_cwd: dict[str, list[tuple[Path, dict, float]]] = {}
        for f in _codex_all_session_files():
            meta = _codex_session_meta(f)
            if meta.get("cwd"):
                by_cwd.setdefault(meta["cwd"], []).append((f, meta, f.stat().st_mtime))
        _codex_project_cache = by_cwd
    return _codex_project_cache


def _codex_iter_projects():
    if not any(d.is_dir() for d in CODEX_SESSION_DIRS):
        return
    for cwd in _codex_projects_map():
        yield ProjectHandle(source="codex", cwd=cwd, key=cwd)


def _codex_project_sessions(project: ProjectHandle) -> list[SessionHandle]:
    files = _codex_projects_map().get(project.cwd, [])
    out = []
    for f, meta, mtime in files:
        out.append(
            SessionHandle(
                source="codex",
                uuid=meta.get("session_id") or rollout.plain_path(f).stem,
                project_cwd=project.cwd,
                path=f,
                mtime=mtime,
            )
        )
    return out


def _codex_iter_turns(path: Path):
    """Normalize Codex's `response_item` stream (OpenAI Responses-API items)
    into the common Turn/blocks shape. `developer`-role messages (Codex's
    permissions/sandbox preamble) are never yielded at all — same as Claude's
    own system prompt never appearing as a turn."""
    with _up_to_damage(path), rollout.open_transcript(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") != "response_item":
                continue
            payload = event.get("payload") or {}
            ts = event.get("timestamp", "")
            pt = payload.get("type")

            if pt == "message":
                role = payload.get("role")
                if role == "developer":
                    continue
                texts = [
                    b.get("text", "")
                    for b in (payload.get("content") or [])
                    if isinstance(b, dict) and b.get("type") in ("input_text", "output_text") and b.get("text")
                ]
                if texts:
                    yield Turn(ts=ts, role=role, blocks=[{"type": "text", "text": t} for t in texts])
            elif pt == "reasoning":
                texts = [
                    s.get("text", "")
                    for s in (payload.get("summary") or [])
                    if isinstance(s, dict) and s.get("text")
                ]
                if texts:
                    yield Turn(ts=ts, role="assistant", blocks=[{"type": "thinking", "thinking": "\n".join(texts)}])
            elif pt == "function_call":
                try:
                    tool_input = json.loads(payload.get("arguments") or "{}")
                except json.JSONDecodeError:
                    tool_input = {"raw": payload.get("arguments")}
                yield Turn(ts=ts, role="assistant", blocks=[{"type": "tool_use", "name": payload.get("name", "?"), "input": tool_input}])
            elif pt == "function_call_output":
                yield Turn(ts=ts, role="user", blocks=[{"type": "tool_result", "content": payload.get("output")}])
            elif pt in ("tool_search_call", "web_search_call", "custom_tool_call"):
                name = payload.get("name") or pt
                tool_input = payload.get("arguments") or payload.get("action") or payload.get("input") or {}
                yield Turn(ts=ts, role="assistant", blocks=[{"type": "tool_use", "name": name, "input": tool_input}])
            elif pt in ("tool_search_output", "custom_tool_call_output"):
                content = payload.get("output")
                if content is None:
                    content = payload.get("tools")
                yield Turn(ts=ts, role="user", blocks=[{"type": "tool_result", "content": content}])


def _codex_drop_noise(turns: list[Turn]) -> list[Turn]:
    """Drop the AGENTS.md dump Codex prepends as its own separate `user` turn
    (distinct from Claude's noise pattern: here it's the *first* of the two
    turns that's synthetic, identified by its distinctive prefix, not a
    positional "second consecutive user turn" rule)."""
    out = []
    for t in turns:
        if t.role == "user" and all(b.get("type") == "text" for b in t.blocks):
            text = " ".join(b.get("text", "") for b in t.blocks)
            if text.startswith(_AGENTS_MD_PREFIX):
                continue
        out.append(t)
    return out


def _codex_session_tokens(path: Path) -> int | None:
    """Sum each API call's *new* tokens (`last_token_usage.input_tokens -
    cached_input_tokens + output_tokens`) across every `token_count` event.

    `total_token_usage` looks tempting (it's a ready-made running total) but
    it has the same problem as Claude Code's cache fields: each call resends
    nearly the whole growing conversation, and `total_token_usage.input_tokens`
    is a cumulative sum of those ever-growing per-call inputs — it balloons
    into the tens of millions for long sessions (verified: 22M on a 292-turn
    session, dominated by `cached_input_tokens`). Summing each call's non-cached
    input + output instead tracks genuinely new content, consistent with how
    Claude Code's total is computed."""
    total = 0
    found = False
    with _up_to_damage(path), rollout.open_transcript(path) as f:
        for line in f:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") != "event_msg":
                continue
            payload = event.get("payload") or {}
            if payload.get("type") != "token_count":
                continue
            usage = (payload.get("info") or {}).get("last_token_usage")
            if not usage:
                continue
            found = True
            total += (
                usage.get("input_tokens", 0)
                - usage.get("cached_input_tokens", 0)
                + usage.get("output_tokens", 0)
            )
    return total if found else None


# ---------------------------------------------------------------------------
# Cursor backend
#
# Everything lives in one SQLite database:
# ~/Library/Application Support/Cursor/User/globalStorage/state.vscdb —
# `composerHeaders` (one row per chat: composerId, workspaceId, a JSON
# `value` with the real title + native unread flag) and `cursorDiskKV` (blob
# store: `composerData:<id>` gives the ordered bubble list,
# `bubbleId:<composerId>:<bubbleId>` gives each bubble's actual text).
# workspaceId resolves to a real path via that workspace's own
# workspaceStorage/<id>/workspace.json. Opened read-only (`mode=ro` URI) so a
# live Cursor instance writing to the same file is never disturbed — no
# snapshot-copy needed (unlike imessage-cli's chat.db) since SQLite's own WAL
# readers already get a consistent view without one, and this db is far too
# large (often 1GB+) to copy on every invocation.
# ---------------------------------------------------------------------------

_cursor_project_cache: dict[str, tuple[str, list[dict]]] | None = None
_cursor_workspace_cwd_cache: dict[str, str | None] = {}


def _cursor_connect() -> sqlite3.Connection | None:
    if not CURSOR_GLOBAL_DB.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{CURSOR_GLOBAL_DB}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.OperationalError as exc:
        log.debug("Cursor database unavailable: %s", exc)
        return None


def _cursor_workspace_cwd(workspace_id: str) -> str | None:
    if workspace_id in _cursor_workspace_cwd_cache:
        return _cursor_workspace_cwd_cache[workspace_id]
    ws_json = CURSOR_WORKSPACE_STORAGE / workspace_id / "workspace.json"
    cwd = None
    if ws_json.is_file():
        try:
            data = json.loads(ws_json.read_text())
        except (json.JSONDecodeError, OSError):
            data = {}
        folder = data.get("folder")
        if folder and folder.startswith("file://"):
            from urllib.parse import unquote, urlparse

            cwd = unquote(urlparse(folder).path)
        elif folder:
            cwd = folder
    _cursor_workspace_cwd_cache[workspace_id] = cwd
    return cwd


def _cursor_iter_composer_headers():
    conn = _cursor_connect()
    if conn is None:
        return
    try:
        rows = conn.execute(
            "SELECT composerId, workspaceId, createdAt, lastUpdatedAt, isArchived, value FROM composerHeaders"
        ).fetchall()
    except sqlite3.OperationalError:
        # Older/partial Cursor installs have a state.vscdb without this table.
        return
    finally:
        conn.close()
    for r in rows:
        try:
            value = json.loads(r["value"]) if r["value"] else {}
        except json.JSONDecodeError:
            value = {}
        if not r["workspaceId"]:
            continue
        yield {
            "composer_id": r["composerId"],
            "workspace_id": r["workspaceId"],
            "last_updated_at": r["lastUpdatedAt"] or r["createdAt"] or 0,
            "name": value.get("name") or "",
            "has_unread": bool(value.get("hasUnreadMessages")),
        }


def _cursor_projects_map() -> dict[str, tuple[str, list[dict]]]:
    global _cursor_project_cache
    if _cursor_project_cache is None:
        by_ws: dict[str, list[dict]] = {}
        for h in _cursor_iter_composer_headers():
            by_ws.setdefault(h["workspace_id"], []).append(h)
        cache: dict[str, tuple[str, list[dict]]] = {}
        for ws_id, headers in by_ws.items():
            cwd = _cursor_workspace_cwd(ws_id)
            if not cwd:
                continue
            headers.sort(key=lambda h: h["last_updated_at"], reverse=True)
            cache[cwd] = (ws_id, headers)
        _cursor_project_cache = cache
    return _cursor_project_cache


def _cursor_iter_projects():
    if _cursor_connect() is None:
        return
    for cwd in _cursor_projects_map():
        yield ProjectHandle(source="cursor", cwd=cwd, key=cwd)


def _cursor_project_sessions(project: ProjectHandle) -> list[SessionHandle]:
    _, headers = _cursor_projects_map().get(project.cwd, (None, []))
    return [
        SessionHandle(
            source="cursor",
            uuid=h["composer_id"],
            project_cwd=project.cwd,
            composer_id=h["composer_id"],
            mtime=h["last_updated_at"] / 1000.0,
            unread_native=h["has_unread"],
            title_hint=h["name"] or None,
        )
        for h in headers
    ]


def _cursor_iter_turns(composer_id: str) -> list[Turn]:
    conn = _cursor_connect()
    if conn is None:
        return []
    try:
        row = conn.execute(
            "SELECT value FROM cursorDiskKV WHERE key = ?", (f"composerData:{composer_id}",)
        ).fetchone()
        if not row:
            return []
        try:
            data = json.loads(row[0])
        except (json.JSONDecodeError, TypeError):  # TypeError: a NULL row
            return []
        turns = []
        for bh in data.get("fullConversationHeadersOnly") or []:
            bubble_id = bh.get("bubbleId")
            if not bubble_id:
                continue
            brow = conn.execute(
                "SELECT value FROM cursorDiskKV WHERE key = ?",
                (f"bubbleId:{composer_id}:{bubble_id}",),
            ).fetchone()
            if not brow:
                continue
            try:
                bubble = json.loads(brow[0])
            except (json.JSONDecodeError, TypeError):  # TypeError: a NULL bubble row
                continue
            role = {1: "user", 2: "assistant"}.get(bubble.get("type"))
            if role is None:
                continue
            blocks = []
            text = bubble.get("text") or ""
            if text:
                blocks.append({"type": "text", "text": text})
            for tb in bubble.get("allThinkingBlocks") or []:
                if isinstance(tb, dict) and tb.get("text"):
                    blocks.append({"type": "thinking", "thinking": tb["text"]})
            for tr in bubble.get("toolResults") or []:
                if isinstance(tr, dict):
                    blocks.append({"type": "tool_result", "content": json.dumps(tr, ensure_ascii=False)})
            if not blocks:
                continue
            turns.append(Turn(ts=bubble.get("createdAt") or "", role=role, blocks=blocks))
        return turns
    finally:
        conn.close()


def _cursor_session_tokens(composer_id: str) -> int | None:
    """Sum each bubble's `tokenCount.{inputTokens,outputTokens}` across the
    composer — Cursor tracks this per-bubble rather than as a running total."""
    conn = _cursor_connect()
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT value FROM cursorDiskKV WHERE key = ?", (f"composerData:{composer_id}",)
        ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[0])
        except (json.JSONDecodeError, TypeError):  # TypeError: a NULL row
            return None
        total = 0
        found = False
        for bh in data.get("fullConversationHeadersOnly") or []:
            bubble_id = bh.get("bubbleId")
            if not bubble_id:
                continue
            brow = conn.execute(
                "SELECT value FROM cursorDiskKV WHERE key = ?",
                (f"bubbleId:{composer_id}:{bubble_id}",),
            ).fetchone()
            if not brow:
                continue
            try:
                bubble = json.loads(brow[0])
            except (json.JSONDecodeError, TypeError):  # TypeError: a NULL bubble row
                continue
            token_count = bubble.get("tokenCount")
            if not token_count:
                continue
            found = True
            total += token_count.get("inputTokens", 0) + token_count.get("outputTokens", 0)
        return total if found else None
    finally:
        conn.close()


def _cursor_composer_ids_matching(needle: str) -> set[str] | None:
    """SQL-level prefilter across every bubble's text in one query (there's
    no cheap single-file byte-check available the way there is for
    Claude/Codex's flat JSONL files) — returns None if Cursor isn't
    available at all, so callers can skip it entirely."""
    conn = _cursor_connect()
    if conn is None:
        return None
    try:
        rows = conn.execute(
            "SELECT key FROM cursorDiskKV WHERE key LIKE 'bubbleId:%' AND value LIKE ?",
            (f"%{needle}%",),
        ).fetchall()
    finally:
        conn.close()
    ids: set[str] = set()
    for (key,) in rows:
        parts = key.split(":")
        if len(parts) == 3:
            ids.add(parts[1])
    return ids


# ---------------------------------------------------------------------------
# Cursor CLI (cursor-cli) backend
#
# `cursor-agent` keeps each chat in its own directory,
# ~/.cursor/chats/<workspace-hash>/<chat-id>/: a `meta.json` (cwd, title,
# createdAtMs/updatedAtMs, hasConversation) next to a `store.db` SQLite file
# whose `blobs` table holds the transcript, one JSON message per row in
# insertion order (`role` system/user/assistant/tool) between binary rows this
# reader skips. Subagent runs get a `store.db` without a `meta.json`; they are
# left out, the way Claude Code sidechains are. A live chat is a WAL database
# and opens `mode=ro` like the IDE store; an idle one has been checkpointed
# and lost its `-wal`/`-shm` files, which `mode=ro` cannot recreate, so it
# falls back to `immutable=1`, only while no `-wal` exists that the fallback
# would not read. Override the home with $CURSOR_CLI_HOME.
# ---------------------------------------------------------------------------

CURSOR_CLI_HOME = Path(os.environ.get("CURSOR_CLI_HOME", str(Path.home() / ".cursor")))
CURSOR_CLI_CHATS_DIR = CURSOR_CLI_HOME / "chats"

_CURSOR_CLI_QUERY_RE = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.DOTALL)
_CURSOR_CLI_TIMESTAMP_RE = re.compile(r"<timestamp>(.*?)</timestamp>")
_CURSOR_CLI_STAMP_RE = re.compile(r"\w+, (\w+ \d+, \d+, \d+:\d+ [AP]M) \(UTC(?:([+-])(\d+)(?::(\d+))?)?\)")

_cursor_cli_project_cache: dict[str, list[tuple[Path, dict]]] | None = None


def _cursor_cli_projects_map() -> dict[str, list[tuple[Path, dict]]]:
    global _cursor_cli_project_cache
    if _cursor_cli_project_cache is None:
        by_cwd: dict[str, list[tuple[Path, dict]]] = {}
        for meta_path in CURSOR_CLI_CHATS_DIR.glob("*/*/meta.json"):
            try:
                meta = json.loads(meta_path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(meta, dict):
                continue
            if meta.get("cwd") and meta.get("hasConversation") and (meta_path.parent / "store.db").is_file():
                by_cwd.setdefault(meta["cwd"], []).append((meta_path.parent, meta))
        _cursor_cli_project_cache = by_cwd
    return _cursor_cli_project_cache


def _cursor_cli_iter_projects():
    for cwd in _cursor_cli_projects_map():
        yield ProjectHandle(source="cursor-cli", cwd=cwd, key=cwd)


def _cursor_cli_project_sessions(project: ProjectHandle) -> list[SessionHandle]:
    return [
        SessionHandle(
            source="cursor-cli",
            uuid=chat_dir.name,
            project_cwd=project.cwd,
            path=chat_dir / "store.db",
            mtime=(meta.get("updatedAtMs") or meta.get("createdAtMs") or 0) / 1000.0,
            title_hint=meta.get("title") or None,
        )
        for chat_dir, meta in _cursor_cli_projects_map().get(project.cwd, [])
    ]


def _cursor_cli_rows(db: Path) -> list[bytes]:
    queries = ["mode=ro"]
    if not db.with_name(db.name + "-wal").exists():
        queries.append("mode=ro&immutable=1")  # Never create a missing store during fallback.
    for query in queries:
        try:
            # Escape path delimiters so URI options always enforce read-only access.
            conn = sqlite3.connect(f"{db.resolve().as_uri()}?{query}", uri=True)
        except sqlite3.OperationalError:
            continue
        try:
            return [row[0] for row in conn.execute("SELECT data FROM blobs ORDER BY rowid")]
        except sqlite3.OperationalError as exc:
            log.debug("Cursor CLI store %s not readable with %s: %s", db, query, exc)
        finally:
            conn.close()
    return []


def _cursor_cli_iso(stamp: str) -> str:
    """`Tuesday, Sep 15, 2026, 2:49 PM (UTC+2)` → ISO 8601 with that offset."""
    m = _CURSOR_CLI_STAMP_RE.fullmatch(stamp.strip())
    if not m:
        return ""
    try:
        offset = timedelta(hours=int(m.group(3) or 0), minutes=int(m.group(4) or 0))
        if m.group(2) == "-":
            offset = -offset
        return datetime.strptime(m.group(1), "%b %d, %Y, %I:%M %p").replace(tzinfo=timezone(offset)).isoformat()
    except (ValueError, OverflowError):
        # Invalid stored dates must not prevent reading the conversation.
        return ""


def _cursor_cli_iter_turns(db: Path) -> list[Turn]:
    """Normalize Cursor CLI messages into Turn/blocks.

    A typed prompt is a user message whose text parts carry a `<timestamp>`
    and the prompt inside `<user_query>`; the string-bodied environment
    preamble that opens every chat and the other injected parts (attached
    skills, workspace context) are not turns. Assistant and tool messages
    store no timestamp, so they carry the preceding prompt's.
    """
    turns: list[Turn] = []
    ts = ""
    for data in _cursor_cli_rows(db):
        try:
            message = json.loads(data)
        except ValueError:
            continue  # binary row
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        content = message.get("content")
        parts = [p for p in content if isinstance(p, dict)] if isinstance(content, list) else []
        blocks: list[dict] = []
        if role == "user":
            text = "\n".join(p.get("text") or "" for p in parts)
            stamp = _CURSOR_CLI_TIMESTAMP_RE.search(text)
            if stamp:
                ts = _cursor_cli_iso(stamp.group(1))
            query = _CURSOR_CLI_QUERY_RE.search(text)
            if query:
                blocks.append({"type": "text", "text": query.group(1)})
        elif role == "assistant":
            for p in parts:
                pt = p.get("type")
                if pt == "text" and p.get("text"):
                    blocks.append({"type": "text", "text": p["text"]})
                elif pt == "reasoning" and p.get("text"):
                    blocks.append({"type": "thinking", "thinking": p["text"]})
                elif pt == "tool-call":
                    blocks.append({"type": "tool_use", "name": p.get("toolName", "?"), "input": p.get("args") or {}})
        elif role == "tool":
            for p in parts:
                if p.get("type") == "tool-result":
                    result = p.get("result")
                    body = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
                    blocks.append({"type": "tool_result", "content": body})
            role = "user"
        if blocks:
            turns.append(Turn(ts=ts, role=role, blocks=blocks))
    return turns


# ---------------------------------------------------------------------------
# Oh My Pi (omp) backend
#
# ~/.omp/agent/sessions/<cwd-encoded>/<timestamp>_<uuid>.jsonl — one
# JSON-lines file per session. Directory names are lossy encodings of the
# cwd (same idea as Claude Code); the authoritative cwd/id/title live on
# the `session` event inside the file, so this backend groups by that
# recorded cwd the way Codex does. Override the home with $OMP_HOME.
# ---------------------------------------------------------------------------

OMP_HOME = Path(os.environ.get("OMP_HOME", str(Path.home() / ".omp")))
OMP_SESSIONS_DIR = OMP_HOME / "agent" / "sessions"

_omp_project_cache: dict[str, list[tuple[Path, dict]]] | None = None


def _omp_all_session_files() -> list[Path]:
    if not OMP_SESSIONS_DIR.is_dir():
        return []
    return sorted(
        (p for p in OMP_SESSIONS_DIR.rglob("*.jsonl") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def _omp_session_meta(path: Path) -> dict:
    """id / cwd / title from the opening `session`/`title`/`title_change` lines."""
    meta: dict = {"cwd": None, "session_id": None, "title": ""}
    with path.open(encoding="utf-8") as f:
        for i, line in enumerate(f):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = event.get("type")
            if t == "session":
                meta["cwd"] = event.get("cwd") or meta["cwd"]
                meta["session_id"] = event.get("id") or meta["session_id"]
                if event.get("title"):
                    meta["title"] = event["title"]
            elif t in ("title", "title_change") and event.get("title"):
                meta["title"] = event["title"]
            if i > 40 and meta["cwd"] and meta["session_id"] and meta["title"]:
                break
    if not meta["session_id"]:
        stem = path.stem
        meta["session_id"] = stem.split("_", 1)[1] if "_" in stem else stem
    return meta


def _omp_projects_map() -> dict[str, list[tuple[Path, dict]]]:
    global _omp_project_cache
    if _omp_project_cache is None:
        by_cwd: dict[str, list[tuple[Path, dict]]] = {}
        for f in _omp_all_session_files():
            meta = _omp_session_meta(f)
            cwd = meta.get("cwd")
            if cwd:
                by_cwd.setdefault(cwd, []).append((f, meta))
        _omp_project_cache = by_cwd
    return _omp_project_cache


def _omp_iter_projects():
    if not OMP_SESSIONS_DIR.is_dir():
        return
    for cwd in _omp_projects_map():
        yield ProjectHandle(source="omp", cwd=cwd, key=cwd)


def _omp_project_sessions(project: ProjectHandle) -> list[SessionHandle]:
    files = _omp_projects_map().get(project.cwd, [])
    out = []
    for f, meta in files:
        out.append(
            SessionHandle(
                source="omp",
                uuid=meta.get("session_id") or f.stem,
                project_cwd=project.cwd,
                path=f,
                mtime=f.stat().st_mtime,
                title_hint=meta.get("title") or None,
            )
        )
    return out


def _omp_iter_turns(path: Path):
    """Normalize omp `message` events into Turn/blocks.

    `developer`-role compaction resumes are skipped (same as Codex's
    permissions preamble). `toolResult` becomes a tool_result block so
    compact rendering drops it and `--raw` keeps it.
    """
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") != "message":
                continue
            message = event.get("message") or {}
            role = message.get("role")
            ts = event.get("timestamp", "")
            content = message.get("content") or []

            if role == "developer":
                continue
            if role == "toolResult":
                texts = [
                    b.get("text", "")
                    for b in content
                    if isinstance(b, dict) and b.get("text")
                ]
                body = "\n".join(t for t in texts if t) or str(content)
                yield Turn(
                    ts=ts,
                    role="user",
                    blocks=[{"type": "tool_result", "content": body}],
                )
                continue
            if role not in ("user", "assistant"):
                continue

            blocks: list[dict] = []
            for b in content:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text" and b.get("text"):
                    blocks.append({"type": "text", "text": b["text"]})
                elif bt == "thinking" and b.get("thinking"):
                    blocks.append({"type": "thinking", "thinking": b["thinking"]})
                elif bt == "toolCall":
                    blocks.append(
                        {
                            "type": "tool_use",
                            "name": b.get("name", "?"),
                            "input": b.get("arguments") or {},
                        }
                    )
            if blocks:
                yield Turn(ts=ts, role=role, blocks=blocks)


def _omp_session_tokens(path: Path) -> int | None:
    """Input + output only — cacheRead/cacheWrite excluded, same as Claude."""
    total = 0
    found = False
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") != "message":
                continue
            message = event.get("message") or {}
            if message.get("role") != "assistant":
                continue
            usage = message.get("usage")
            if not usage:
                continue
            found = True
            total += usage.get("input", 0) + usage.get("output", 0)
    return total if found else None


# ---------------------------------------------------------------------------
# Antigravity CLI (agy) backend
#
# ~/.gemini/antigravity-cli/brain/<conversation id>/.system_generated/logs/
# transcript_full.jsonl — one JSON-lines file per conversation, one line per
# step (`USER_INPUT`, `PLANNER_RESPONSE`, `GENERIC` tool output, `SYSTEM_MESSAGE`,
# `ERROR_MESSAGE`). `transcript.jsonl` beside it truncates long fields. The
# title and workspace live in agy's own `conversation_summaries.db` index.
# Override the home with $ONE_CONV_AGY_HOME.
# ---------------------------------------------------------------------------

AGY_HOME = Path(os.environ.get("ONE_CONV_AGY_HOME", str(Path.home() / ".gemini" / "antigravity-cli")))
AGY_BRAIN_DIR = AGY_HOME / "brain"
_AGY_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.DOTALL)
# agy opens every tool output with its start and end times, often twice.
_AGY_TIMING_RE = re.compile(r"\A(?:(?:Created|Completed) At: [^\n]*\n)+")
# The block's own tag opens a line; agy's preamble names the tag mid-sentence.
_AGY_SYSTEM_MESSAGE_RE = re.compile(r"(?:^|\n)<SYSTEM_MESSAGE>\n?(.*?)\n?</SYSTEM_MESSAGE>", re.DOTALL)

_agy_project_cache: dict[str, list[tuple[Path, dict]]] | None = None


def _agy_transcript(folder: Path) -> Path | None:
    logs = folder / ".system_generated" / "logs"
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        if (logs / name).is_file():
            return logs / name
    return None


def _agy_index() -> dict[str, dict]:
    """conversation id -> {cwd, title} from agy's summaries index; empty when it is missing."""
    database = AGY_HOME / "conversation_summaries.db"
    if not database.is_file():
        return {}
    try:
        with sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=2) as conn:
            rows = conn.execute("SELECT conversation_id, title, preview, workspace_uris FROM conversation_summaries").fetchall()
    except sqlite3.Error as error:
        log.warning("agy conversation index unreadable: %s", error)
        return {}
    index = {}
    for conversation_id, title, preview, workspaces in rows:
        try:
            uris = json.loads(workspaces or "[]")
        except ValueError:
            uris = []
        cwd = next((uri.removeprefix("file://") for uri in uris if isinstance(uri, str) and uri.startswith("file://")), None)
        index[conversation_id] = {"cwd": cwd, "title": (title or "").strip() or (preview or "").strip()}
    return index


def _agy_history_cwds() -> dict[str, str]:
    """conversation id -> workspace from agy's prompt history, for conversations the index lacks."""
    cwds: dict[str, str] = {}
    try:
        lines = (AGY_HOME / "history.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return cwds
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("conversationId") and row.get("workspace"):
            cwds.setdefault(row["conversationId"], row["workspace"])
    return cwds


def _agy_projects_map() -> dict[str, list[tuple[Path, dict]]]:
    global _agy_project_cache
    if _agy_project_cache is None:
        by_cwd: dict[str, list[tuple[Path, dict]]] = {}
        if AGY_BRAIN_DIR.is_dir():
            index, history = _agy_index(), None
            for folder in AGY_BRAIN_DIR.iterdir():
                path = _agy_transcript(folder) if folder.is_dir() else None
                if path is None:
                    continue
                meta = index.get(folder.name) or {}
                cwd = meta.get("cwd")
                if not cwd:
                    history = _agy_history_cwds() if history is None else history
                    cwd = history.get(folder.name, "(unknown workspace)")
                by_cwd.setdefault(cwd, []).append((path, {"session_id": folder.name, "title": meta.get("title") or ""}))
        _agy_project_cache = by_cwd
    return _agy_project_cache


def _agy_iter_projects():
    for cwd in _agy_projects_map():
        yield ProjectHandle(source="agy", cwd=cwd, key=cwd)


def _agy_project_sessions(project: ProjectHandle) -> list[SessionHandle]:
    return sorted((SessionHandle(source="agy", uuid=meta["session_id"], project_cwd=project.cwd, path=path,
                                 mtime=path.stat().st_mtime, title_hint=meta.get("title") or None)
                   for path, meta in _agy_projects_map().get(project.cwd, [])),
                  key=lambda handle: handle.mtime, reverse=True)


def _agy_iter_turns(path: Path):
    """Normalize agy steps into Turn/blocks.

    A prompt's `<USER_REQUEST>` is its text; the metadata agy appends is dropped. Tool output
    (`GENERIC`) and system notices become tool_result blocks, so compact rendering drops them
    and `--raw` keeps them, except a relayed one-conv message, which reads as a user turn.
    Errors agy retries (capacity, transport) are not conversation.
    """
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                step = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(step, dict):
                continue
            kind, ts, content = step.get("type"), step.get("created_at", ""), step.get("content") or ""
            if kind == "USER_INPUT":
                match = _AGY_USER_REQUEST_RE.search(content)
                text = (match.group(1) if match else content).strip()
                if text:
                    yield Turn(ts=ts, role="user", blocks=[{"type": "text", "text": text}])
            elif kind == "PLANNER_RESPONSE":
                blocks: list[dict] = []
                if step.get("thinking"):
                    blocks.append({"type": "thinking", "thinking": step["thinking"]})
                if content.strip():
                    blocks.append({"type": "text", "text": content})
                for call in step.get("tool_calls") or []:
                    if isinstance(call, dict):
                        blocks.append({"type": "tool_use", "name": call.get("name", "?"), "input": call.get("args") or {}})
                if blocks:
                    yield Turn(ts=ts, role="assistant", blocks=blocks)
            elif kind == "SYSTEM_MESSAGE" and "<one-conv-message" in content:
                match = _AGY_SYSTEM_MESSAGE_RE.search(content)
                yield Turn(ts=ts, role="user", blocks=[{"type": "text", "text": (match.group(1) if match else content).strip()}])
            elif kind in ("GENERIC", "SYSTEM_MESSAGE") and content.strip():
                body = _AGY_TIMING_RE.sub("", content)
                yield Turn(ts=ts, role="user", blocks=[{"type": "tool_result", "content": body or content}])


def _agy_session_tokens(path: Path) -> int | None:
    """Input + output only — cache reads excluded, same as Claude."""
    total = 0
    found = False
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                step = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(step, dict) or step.get("type") != "PLANNER_RESPONSE":
                continue
            if "input_tokens" in step or "output_tokens" in step:
                found = True
                total += int(step.get("input_tokens") or 0) + int(step.get("output_tokens") or 0)
    return total if found else None


# ---------------------------------------------------------------------------
# Unified dispatch — every command operates on ProjectHandle/SessionHandle,
# regardless of which backend produced them
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# ChatGPT web (chatgpt.com) — synced to a local cache, then read like any
# other source
# ---------------------------------------------------------------------------

# chatgpt.com has no local transcript store, so this source is a two-step:
# `chatgpt sync` pulls conversations over the web API into CHATGPT_CACHE, and
# every read command works off that cache — so `chats`/`read`/`search` stay
# offline and fast, exactly like the file-backed sources.
def _default_chatgpt_cache() -> Path:
    override = os.environ.get("ONE_CONV_CHATGPT_CACHE") or os.environ.get("AGENT_CONV_CHATGPT_CACHE")
    if override:
        return Path(override)
    legacy = Path.home() / ".cache" / "agent-conv-cli"
    try:
        if legacy.exists():
            return legacy / "chatgpt"
    except OSError:
        pass
    return Path.home() / ".cache" / "one-conv-cli" / "chatgpt"


CHATGPT_CACHE = _default_chatgpt_cache()
CHATGPT_HOST = "https://chatgpt.com"
CHATGPT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)

# Chromium cookie stores this CLI knows how to open, as
# (label, glob of the cookie sqlite, keychain service holding the AES key).
CHATGPT_COOKIE_SOURCES = [
    ("chrome", "~/Library/Application Support/Google/Chrome/*/Cookies", "Chrome Safe Storage"),
    ("arc", "~/Library/Application Support/Arc/User Data/*/Cookies", "Arc Safe Storage"),
    ("brave", "~/Library/Application Support/BraveSoftware/Brave-Browser/*/Cookies", "Brave Safe Storage"),
    ("edge", "~/Library/Application Support/Microsoft Edge/*/Cookies", "Microsoft Edge Safe Storage"),
    ("chromium", "~/Library/Application Support/Chromium/*/Cookies", "Chromium Safe Storage"),
]
# Profiles `connect --login` opens, as <root>/<browser label>/<login name>/. Each holds a
# login of its own, so signing out in an everyday profile never revokes it.
LOGIN_PROFILES_DIR = Path(os.environ.get("ONE_CONV_LOGIN_PROFILES", str(STATE_DIR / "browser-profiles")))

# ChatGPT wraps inline render directives in private-use codepoints:
# <kind><json>. They carry no prose, so they're stripped.
_CHATGPT_PUA_RE = re.compile("\ue200.*?\ue201", re.DOTALL)
_CHATGPT_PUA_STRAY_RE = re.compile("[\ue200-\ue206]")
_KEYCHAIN_INTERACTION_LOCK = threading.Lock()


def _keychain_copy_without_ui(security, query, result):
    """Serialize process-wide suppression required by file-based macOS keychains."""
    import ctypes as c
    security.SecKeychainGetUserInteractionAllowed.argtypes = [c.POINTER(c.c_ubyte)]
    security.SecKeychainGetUserInteractionAllowed.restype = c.c_int32
    security.SecKeychainSetUserInteractionAllowed.argtypes = [c.c_ubyte]
    security.SecKeychainSetUserInteractionAllowed.restype = c.c_int32
    with _KEYCHAIN_INTERACTION_LOCK:
        previous = c.c_ubyte()
        if security.SecKeychainGetUserInteractionAllowed(c.byref(previous)) != 0:
            return None
        if security.SecKeychainSetUserInteractionAllowed(False) != 0:
            return None
        try:
            status = security.SecItemCopyMatching(query, result)
        finally:
            restored = security.SecKeychainSetUserInteractionAllowed(previous.value)
        return status if restored == 0 else None


def _chatgpt_keychain_key(service: str) -> bytes | None:
    """Derive the cookie key only when Keychain permits access without prompting."""
    try:
        from Crypto.Protocol.KDF import PBKDF2
    except ImportError:
        return None
    secret = _silent_keychain_secret(service)
    if secret is None:
        return None
    return PBKDF2(
        secret, b"saltysalt", 16, count=1003,
        prf=lambda p, s: hmac.new(p, s, hashlib.sha1).digest(),
    )


def _silent_keychain_secret(service: str) -> bytes | None:
    """Background history discovery must never present a system password dialog."""
    if sys.platform != "darwin":
        return None
    from one_conv.native_auth import helper_path, read_secret
    if helper_path().exists():
        return read_secret(service)
    import ctypes as c
    try:
        cf = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        security = c.CDLL("/System/Library/Frameworks/Security.framework/Security")
        cf.CFStringCreateWithCString.argtypes = [c.c_void_p, c.c_char_p, c.c_uint32]
        cf.CFStringCreateWithCString.restype = c.c_void_p
        cf.CFDictionaryCreate.argtypes = [c.c_void_p, c.POINTER(c.c_void_p), c.POINTER(c.c_void_p), c.c_long, c.c_void_p, c.c_void_p]
        cf.CFDictionaryCreate.restype = c.c_void_p
        cf.CFRelease.argtypes = [c.c_void_p]
        cf.CFDataGetLength.argtypes = [c.c_void_p]
        cf.CFDataGetLength.restype = c.c_long
        cf.CFDataGetBytePtr.argtypes = [c.c_void_p]
        cf.CFDataGetBytePtr.restype = c.c_void_p
        security.SecItemCopyMatching.argtypes = [c.c_void_p, c.POINTER(c.c_void_p)]
        security.SecItemCopyMatching.restype = c.c_int32
        def symbol(name):
            return c.c_void_p.in_dll(security, name).value
        name = cf.CFStringCreateWithCString(None, service.encode(), 0x08000100)
        keys = (c.c_void_p * 4)(*[symbol(key) for key in ("kSecClass", "kSecAttrService", "kSecReturnData", "kSecUseAuthenticationUI")])
        values = (c.c_void_p * 4)(symbol("kSecClassGenericPassword"), name, c.c_void_p.in_dll(cf, "kCFBooleanTrue").value, symbol("kSecUseAuthenticationUIFail"))
        query = cf.CFDictionaryCreate(None, keys, values, 4, None, None)
        result = c.c_void_p()
        try:
            status = _keychain_copy_without_ui(security, query, c.byref(result))
            if status != 0:
                return None
            return c.string_at(cf.CFDataGetBytePtr(result), cf.CFDataGetLength(result))
        finally:
            if result.value:
                cf.CFRelease(result)
            cf.CFRelease(query)
            cf.CFRelease(name)
    except (OSError, ValueError, AttributeError):
        return None


def _chatgpt_decrypt_cookie(encrypted: bytes, key: bytes) -> str | None:
    """Decrypt one Chromium `v10`/`v11` AES-CBC cookie value."""
    if not encrypted or encrypted[:3] not in (b"v10", b"v11"):
        return None
    try:
        from Crypto.Cipher import AES
    except ImportError:
        return None
    try:
        dec = AES.new(key, AES.MODE_CBC, iv=b" " * 16).decrypt(encrypted[3:])
        dec = dec[: -dec[-1]]  # strip PKCS7 padding
        try:
            return dec.decode()
        except UnicodeDecodeError:
            return dec[32:].decode(errors="replace")  # Chrome >= M118 sha256(domain) prefix
    except (ValueError, IndexError):
        return None


def _chatgpt_cookie_jars(domain="chatgpt.com", required_cookie="__Secure-next-auth.session-token"):
    """Yield provider-scoped browser sessions only when Keychain permits silent access."""
    if domain not in ("chatgpt.com", "claude.ai"):
        raise ValueError("Unsupported conversation provider domain")
    keys: dict[str, bytes | None] = {}
    for label, pattern, service in CHATGPT_COOKIE_SOURCES:
        context = click.get_current_context(silent=True)
        browser_filter = (context.obj or {}).get("browser_filter") if context else None
        if browser_filter and label != browser_filter:
            continue
        stores = [(store, f"{label}/{Path(store).parent.name}")
                  for store in sorted(glob.glob(str(Path(pattern).expanduser())))]
        stores += [(str(store), f"{label}/one-conv/{store.parents[1].name}")
                   for store in sorted(LOGIN_PROFILES_DIR.glob(f"{label}/*/Default/Cookies"))]
        for store, profile in stores:
            if service not in keys:
                keys[service] = _chatgpt_keychain_key(service)
            key = keys[service]
            if not key:
                continue
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td) / "Cookies"
                try:
                    shutil.copy2(store, tmp)  # the live db is locked by the browser
                    con = sqlite3.connect(f"file:{tmp}?immutable=1", uri=True)
                    rows = con.execute(
                        "SELECT name, encrypted_value FROM cookies "
                        "WHERE host_key IN (?, ?)", (domain, "." + domain)
                    ).fetchall()
                    con.close()
                except (OSError, sqlite3.Error):
                    continue
            jar: dict[str, str] = {}
            for name, enc in rows:
                value = _chatgpt_decrypt_cookie(bytes(enc), key)
                if value is not None:
                    jar[name] = value
            # next-auth splits a long session JWE across `.0`/`.1`/… cookies;
            # the server accepts only the reassembled one, never both forms.
            chunks = sorted(k for k in jar if k.startswith("__Secure-next-auth.session-token."))
            if chunks:
                jar["__Secure-next-auth.session-token"] = "".join(jar[k] for k in chunks)
                for k in chunks:
                    jar.pop(k)
            if jar.get(required_cookie):
                yield profile, jar


def _session_vault():
    from one_conv.session_vault import SessionVault
    return SessionVault(Path(os.environ.get("ONE_CONV_SESSION_VAULT", str(STATE_DIR / "sessions"))))


def _claude_accounts():
    """Claude organizations from live browser logins plus saved sessions of other logins."""
    from one_conv.browser_auth import claude_accounts
    vault = _session_vault()
    verified: set[str] = set()

    def identity(profile, organizations):
        return profile + ":" + ",".join(sorted(org["uuid"] for org in organizations))

    saved: dict[str, object] = {}

    def remember(profile, cookies, organizations):
        key = identity(profile, organizations)
        verified.add(key)
        names = ", ".join(org.get("name") or org["uuid"] for org in organizations)
        vault.save("claude", key, profile, cookies, description=names)

    def expired(profile, cookies):
        entry = saved.get(cookies.get("sessionKey"))
        if entry is None:
            if "/one-conv/" in profile:
                log.warning("The one-conv Claude login %s is signed out; sign in again with: "
                            "one-conv cloud claude connect --login --profile %s", profile, profile.rsplit("/", 1)[1])
            else:
                log.warning("The Claude login in %s is signed out; sign in again on claude.ai", profile)
            return
        # Signing out on claude.ai revokes the session server-side, so the saved copy is dead too.
        vault.remove("claude", entry.identity)
        log.warning("Removed the saved Claude session for %s: it was signed out on claude.ai. "
                    "Sign in to it again to re-add it.", entry.description or entry.identity)

    def jars():
        live = list(_chatgpt_cookie_jars("claude.ai", "sessionKey"))
        live_keys = {cookies.get("sessionKey") for _, cookies in live}
        yield from live
        # Lazy: live logins are verified first, so an older saved copy never overwrites them.
        for entry in vault.entries("claude"):
            if entry.cookies.get("sessionKey") not in live_keys and entry.identity not in verified:
                saved[entry.cookies.get("sessionKey")] = entry
                yield entry.label, entry.cookies

    yield from claude_accounts(jars, on_verified=remember, on_expired=expired)


def _chatgpt_client(jar: dict[str, str]):
    """A session that reproduces the browser closely enough to pass the WAF:
    Chrome's TLS fingerprint (curl_cffi) plus its cookies and headers."""
    try:
        from curl_cffi import requests as curl_requests
    except ImportError:
        raise click.ClickException(
            "chatgpt sync needs `curl_cffi` — plain HTTP clients are refused by chatgpt.com's WAF."
        )
    session = curl_requests.Session(impersonate="chrome")
    session.headers.update({
        "User-Agent": CHATGPT_UA,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"{CHATGPT_HOST}/",
        "Cookie": "; ".join(f"{k}={v}" for k, v in jar.items()),
    })
    return session


def _chatgpt_authenticate(jar: dict[str, str]) -> dict | None:
    """Trade the browser session cookie for the bearer token the API wants.
    Returns None when that profile is signed out."""
    session = _chatgpt_client(jar)
    try:
        response = session.get(f"{CHATGPT_HOST}/api/auth/session", timeout=30)
        payload = response.json()
    except Exception:
        return None
    token = payload.get("accessToken")
    if not token:
        return None
    if payload.get("error"):
        # A stale token comes back with RefreshAccessTokenError and is refused by every API route.
        log.warning("A ChatGPT session has expired; sign in to chatgpt.com in Chrome again, "
                    "or renew a one-conv login with: one-conv cloud chatgpt connect --login")
        return None
    account = payload.get("account") or {}
    session.headers["Authorization"] = f"Bearer {token}"
    account_id = account.get("id")
    if account_id:
        session.headers["ChatGPT-Account-ID"] = account_id
    return {
        "session": session,
        "jar": _chatgpt_rotated_jar(jar, response),
        "account_id": account_id,
        "email": (payload.get("user") or {}).get("email") or "",
        "plan": account.get("planType") or "",
        "structure": account.get("structure") or "",
    }


def _chatgpt_rotated_jar(jar: dict[str, str], response) -> dict[str, str]:
    """Fold a refreshed session cookie into the jar so the saved copy stays current."""
    token = "__Secure-next-auth.session-token"
    issued = {name: value for name, value in response.cookies.items() if name.startswith(token) and value}
    if not issued:
        return dict(jar)
    chunks = sorted(name for name in issued if name != token)
    fresh = "".join(issued[name] for name in chunks) if chunks else issued[token]
    return {**jar, token: fresh}


def _chatgpt_accounts():
    """Every ChatGPT account from live browser logins plus saved sessions of other logins."""
    token = "__Secure-next-auth.session-token"
    vault = _session_vault()
    seen: set[str] = set()
    live = list(_chatgpt_cookie_jars())
    live_tokens = {jar.get(token) for _, jar in live}
    saved = [(entry.label, entry.cookies) for entry in vault.entries("chatgpt")
             if entry.cookies.get(token) not in live_tokens]
    for label, jar in live + saved:
        auth = _chatgpt_authenticate(jar)
        if not auth or not auth["account_id"] or auth["account_id"] in seen:
            continue
        seen.add(auth["account_id"])
        auth["profile"] = label
        vault.save("chatgpt", auth["account_id"], label, auth.pop("jar"))
        yield auth


def _chatgpt_account_dir(account_id: str) -> Path:
    return CHATGPT_CACHE / account_id


def _chatgpt_cached_accounts() -> list[dict]:
    """Accounts already synced to disk — readable with no network and no
    browser session, so history stays available per account."""
    out = []
    if not CHATGPT_CACHE.is_dir():
        return out
    for meta_path in sorted(CHATGPT_CACHE.glob("*/account.json")):
        try:
            out.append(json.loads(meta_path.read_text()))
        except (OSError, ValueError):
            continue
    return out


def _chatgpt_project_cwd(meta: dict) -> str:
    """ChatGPT has no working directory, so the account is the channel."""
    return f"chatgpt:{meta.get('email') or meta.get('account_id')}"


def _chatgpt_conv_files(account_id: str) -> list[Path]:
    return sorted((_chatgpt_account_dir(account_id) / "conv").glob("*.json"))


def _chatgpt_iter_projects():
    for meta in _chatgpt_cached_accounts():
        if not _chatgpt_conv_files(meta.get("account_id") or ""):
            continue
        yield ProjectHandle(source="chatgpt", cwd=_chatgpt_project_cwd(meta), key=meta["account_id"])


def _chatgpt_project_sessions(project: ProjectHandle) -> list[SessionHandle]:
    handles = []
    for path in _chatgpt_conv_files(project.key):
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        handles.append(
            SessionHandle(
                source="chatgpt",
                uuid=doc.get("conversation_id") or path.stem,
                project_cwd=project.cwd,
                mtime=float(doc.get("update_time") or path.stat().st_mtime),
                path=path,
                title_hint=doc.get("title"),
            )
        )
    handles.sort(key=lambda h: h.mtime, reverse=True)
    return handles


def _chatgpt_asset_id(pointer: str) -> str:
    """The file id inside an asset pointer.

    Plain uploads are `sediment://file_abc` (or `file-service://file-abc`),
    while a page rendered out of a PDF carries the parent's id in the middle:
    `sediment://<hash>#file_abc#p_2.jpg`. Both resolve to `file_abc`, so the
    source document is fetched once rather than once per page.
    """
    tail = (pointer or "").split("://", 1)[-1]
    for segment in tail.split("#"):
        if segment.startswith(("file_", "file-")):
            return segment
    return ""


def _chatgpt_message_assets(message: dict) -> list[dict]:
    """Files carried by one message: uploads live in `metadata.attachments`
    with their real names, inline images only as asset pointers."""
    assets, seen = [], set()
    for attachment in (message.get("metadata") or {}).get("attachments") or []:
        fid = attachment.get("id")
        if not fid or fid in seen:
            continue
        seen.add(fid)
        assets.append({"id": fid, "name": attachment.get("name") or fid,
                       "mime": attachment.get("mime_type") or ""})
    for part in (message.get("content") or {}).get("parts") or []:
        if not isinstance(part, dict):
            continue
        fid = _chatgpt_asset_id(part.get("asset_pointer") or "")
        if not fid or fid in seen:
            continue
        seen.add(fid)
        assets.append({"id": fid, "name": fid, "mime": part.get("content_type") or ""})
    return assets


def _chatgpt_asset_path(account_dir: Path, asset: dict) -> Path:
    """One file per id, keeping the original extension so it opens natively."""
    suffix = Path(asset.get("name") or "").suffix
    return account_dir / "assets" / f"{asset['id']}{suffix}"


def _chatgpt_download_asset(session, account_dir: Path, asset: dict) -> str:
    """Fetch one file: ask for a signed URL, then stream it with the same
    session — the URL is served by chatgpt.com itself and stays cookie-gated.

    Returns "cached", "saved", "missing" (aged out of ChatGPT's storage — a
    permanent 404, not worth retrying) or "quota" (rate-limited, so a later
    run can still get it). The two failures are kept apart so a spent quota
    is never reported as data that no longer exists.
    """
    dest = _chatgpt_asset_path(account_dir, asset)
    if dest.exists():
        return "cached"
    resp = _chatgpt_get_with_backoff(session, f"{CHATGPT_HOST}/backend-api/files/{asset['id']}/download")
    if resp is None:
        return "quota"
    if resp.status_code == 404:
        return "missing"
    if resp.status_code != 200:
        return "missing"
    url = (resp.json() or {}).get("download_url")
    if not url:
        return "missing"
    blob = _chatgpt_get_with_backoff(session, url, timeout=120)
    if blob is None:
        return "quota"
    if blob.status_code != 200:
        return "missing"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(blob.content)
    return "saved"


def _chatgpt_clean(text: str) -> str:
    text = _CHATGPT_PUA_RE.sub("", text)
    return _CHATGPT_PUA_STRAY_RE.sub("", text)


def _chatgpt_blocks(content: dict, names: dict[str, str] | None = None) -> list[dict]:
    """One ChatGPT message body as this CLI's content blocks.

    `names` maps a file id to its uploaded filename, so an attached image or
    PDF reads as itself rather than as an opaque part type.
    """
    names = names or {}
    kind = content.get("content_type")
    if kind == "text":
        text = "\n".join(p for p in (content.get("parts") or []) if isinstance(p, str))
        return [{"type": "text", "text": _chatgpt_clean(text)}]
    if kind == "multimodal_text":
        out = []
        for part in content.get("parts") or []:
            if isinstance(part, str):
                out.append(part)
            elif isinstance(part, dict) and part.get("text"):
                out.append(part["text"])
            elif isinstance(part, dict) and part.get("content_type"):
                fid = _chatgpt_asset_id(part.get("asset_pointer") or "")
                label = names.get(fid) or fid or part["content_type"]
                out.append(f"[{part['content_type']}: {label}]" if fid else f"[{part['content_type']}]")
        return [{"type": "text", "text": _chatgpt_clean("\n".join(out))}]
    if kind == "code":
        # A tool invocation: the model's call, addressed to `recipient`.
        return [{"type": "tool_use", "name": content.get("language") or "code",
                 "input": {"code": content.get("text") or ""}}]
    if kind == "execution_output":
        return [{"type": "tool_result", "content": content.get("text") or ""}]
    if kind == "thoughts":
        thoughts = content.get("thoughts") or []
        text = "\n".join(
            " ".join(filter(None, (t.get("summary"), t.get("content"))))
            for t in thoughts if isinstance(t, dict)
        )
        return [{"type": "thinking", "thinking": text}]
    if kind == "reasoning_recap":
        return [{"type": "thinking", "thinking": content.get("content") or ""}]
    return []


def _chatgpt_iter_turns(path: Path) -> list[Turn]:
    """Turns along the conversation's active branch.

    A ChatGPT conversation is a tree — every regenerate/edit forks a new
    branch — and only the path from `current_node` back to the root is the
    conversation as the user last saw it.
    """
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    mapping = doc.get("mapping") or {}
    chain, node_id, guard = [], doc.get("current_node"), 0
    while node_id and guard <= len(mapping):
        node = mapping.get(node_id)
        if not node:
            break
        chain.append(node)
        node_id = node.get("parent")
        guard += 1
    chain.reverse()

    turns = []
    for node in chain:
        message = node.get("message")
        if not message:
            continue
        role = (message.get("author") or {}).get("role") or "user"
        if role == "system":
            continue  # hidden context the user never wrote or read
        names = {a["id"]: a["name"] for a in _chatgpt_message_assets(message)}
        blocks = [b for b in _chatgpt_blocks(message.get("content") or {}, names)
                  if b.get("text") or b.get("thinking") or b.get("input") or b.get("content")]
        # An upload with no prose of its own still belongs in the transcript,
        # and its filename is the only thing left to show.
        if not blocks and names:
            blocks = [{"type": "text",
                       "text": "\n".join(f"[attachment: {n}]" for n in names.values())}]
        if not blocks:
            continue
        created = message.get("create_time") or doc.get("create_time") or 0
        ts = datetime.fromtimestamp(float(created), tz=timezone.utc).isoformat() if created else ""
        turns.append(Turn(ts=ts, role="user" if role == "user" else "assistant", blocks=blocks))
    return turns


def _chatgpt_download_doc_assets(session, account_dir: Path, doc: dict) -> tuple[int, int, int]:
    """Every file one conversation references, as (saved, gone, rate-limited)."""
    saved = gone = blocked = 0
    for node in (doc.get("mapping") or {}).values():
        for asset in _chatgpt_message_assets(node.get("message") or {}):
            outcome = _chatgpt_download_asset(session, account_dir, asset)
            saved += outcome == "saved"
            gone += outcome == "missing"
            blocked += outcome == "quota"
    return saved, gone, blocked


def _chatgpt_sync_account(auth: dict, limit: int, refresh: bool, assets: bool = False, progress=None) -> dict:
    """Pull one account's conversation list and bodies into the cache."""
    session, account_id = auth["session"], auth["account_id"]
    account_dir = _chatgpt_account_dir(account_id)
    (account_dir / "conv").mkdir(parents=True, exist_ok=True)
    # Written before the bodies are fetched: an interrupted sync still leaves
    # a readable account, and whatever it managed to pull stays usable.
    _chatgpt_write_account(account_dir, auth)

    from one_conv.providers.chatgpt import ChatGPTProvider
    from one_conv.providers.base import JsonTransport
    provider = ChatGPTProvider(session, transport=JsonTransport(session, CHATGPT_HOST, "chatgpt-compat", sleep=time.sleep))
    listed: list[dict] = []
    cursor = None
    while len(listed) < limit:
        page = provider.list_conversations(cursor, min(100, limit - len(listed)))
        listed.extend({"id": item.id, "title": item.title, "update_time": item.updated_at}
                      for item in page.items)
        cursor = page.next_cursor
        if cursor is None:
            break

    fetched = skipped = quota_spent = gone = 0
    saved_assets = missing_assets = blocked_assets = 0
    for item in listed:
        cid = item.get("id")
        if not cid:
            continue
        dest = account_dir / "conv" / f"{cid}.json"
        # update_time is the server's own last-touch, so an unchanged
        # conversation never needs refetching.
        if not refresh and dest.exists():
            try:
                if float(json.loads(dest.read_text()).get("update_time") or 0) >= _chatgpt_epoch(item.get("update_time")):
                    skipped += 1
                    continue
            except (OSError, ValueError):
                pass
        outcome, doc = _chatgpt_fetch_conversation(session, cid)
        if outcome == "missing":
            gone += 1  # deleted between the listing and now
            continue
        if outcome != "ok":
            # Counted for the whole run, never reset: the limit is a quota, not
            # a pace, so once it is spent the occasional conversation that
            # still slips through does not mean the run can finish. Stopping
            # beats crawling for hours — the cache makes the next run resume.
            quota_spent += 1
            if quota_spent >= _CHATGPT_GIVE_UP_AFTER:
                break
            continue
        if progress:
            progress(fetched + skipped + 1, len(listed), item.get("title") or cid)
        _chatgpt_store_conversation(account_dir, cid, doc, item.get("title"))
        fetched += 1
        if assets:
            got, gone_files, blocked = _chatgpt_download_doc_assets(session, account_dir, doc)
            saved_assets += got
            missing_assets += gone_files
            blocked_assets += blocked

    _chatgpt_write_account(account_dir, auth)
    remaining = len(listed) - fetched - skipped - gone
    return {"listed": len(listed), "fetched": fetched, "skipped": skipped,
            "remaining": max(remaining, 0),
            "assets": saved_assets, "assets_missing": missing_assets,
            "assets_blocked": blocked_assets}


def _chatgpt_write_account(account_dir: Path, auth: dict) -> None:
    (account_dir / "conv").mkdir(parents=True, exist_ok=True)
    (account_dir / "account.json").write_text(json.dumps({
        "account_id": auth["account_id"],
        "email": auth["email"],
        "plan": auth["plan"],
        "structure": auth["structure"],
        "synced": datetime.now(timezone.utc).isoformat(),
    }, ensure_ascii=False, indent=2))


# chatgpt.com allows only a couple of conversation reads back-to-back and then
# answers 429 until its window rolls over. Short pauses do not clear it, but a
# long one does, so each body is retried on a widening backoff.
_CHATGPT_BACKOFF = (5, 15, 45)
_CHATGPT_GIVE_UP_AFTER = 3  # consecutive exhausted conversations end the run


def _chatgpt_get_with_backoff(session, url: str, timeout: int = 60):
    """GET `url`, retrying only what a wait can fix. Returns the response —
    including a permanent error like 404 — or None once the quota outlasts
    the backoff schedule, which the caller must not read as "no such thing".
    """
    from one_conv.providers.base import retry_response
    return retry_response(lambda: session.get(url, timeout=timeout),
                          pauses=_CHATGPT_BACKOFF, sleep=time.sleep)


def _chatgpt_fetch_conversation(session, cid: str) -> tuple[str, dict | None]:
    """One conversation body as (outcome, doc).

    "ok" carries the body; "missing" means chatgpt.com no longer has it;
    "quota" means the rate limit outlasted the backoff, so a later run can
    still get it. Keeping the last two apart is what lets sync say whether
    what it skipped is lost or merely deferred.
    """
    from one_conv.providers.chatgpt import conversation_path, validate_chatgpt_document
    from one_conv.providers.base import AuthenticationRequired, ProviderUnavailable, SchemaChanged
    resp = _chatgpt_get_with_backoff(session, CHATGPT_HOST + conversation_path(cid))
    if resp is None:
        return "quota", None
    if resp.status_code == 200:
        try:
            return "ok", validate_chatgpt_document(resp.json())
        except ValueError:
            raise SchemaChanged("ChatGPT conversation no longer returns JSON") from None
    if resp.status_code == 404:
        return "missing", None
    if resp.status_code in (401, 403):
        raise AuthenticationRequired("ChatGPT needs authorization; cached conversations are retained")
    raise ProviderUnavailable(f"ChatGPT conversation read failed: HTTP {resp.status_code}")


def _chatgpt_store_conversation(account_dir: Path, cid: str, doc: dict, title: str | None = None) -> Path:
    """Write one conversation into the cache in the shape readers expect."""
    doc["conversation_id"] = doc.get("conversation_id") or cid
    doc["title"] = doc.get("title") or title
    dest = account_dir / "conv" / f"{cid}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(doc, ensure_ascii=False))
    return dest


def _chatgpt_remote_search(session, query: str, limit: int, *, strict: bool = False) -> list[dict]:
    """Search chatgpt.com's own index of the account's conversations.

    This is the one read that does not need a sync: the server matches across
    the entire history, including conversations never pulled locally, and
    returns the matching message as a snippet.
    """
    from urllib.parse import urlencode

    from one_conv.providers.chatgpt import ChatGPTProvider
    from one_conv.providers.base import ProviderError, ProviderUnavailable, SchemaChanged

    class SearchTransport:
        """Adapt the compatibility retry seam to the shared provider parser."""

        def get(self, path, params=None):
            response = _chatgpt_get_with_backoff(session, f"{CHATGPT_HOST}{path}?{urlencode(params or {})}")
            if response is None or response.status_code != 200:
                raise ProviderUnavailable("Online conversation search is unavailable; local results are still shown")
            try:
                return response.json()
            except ValueError:
                raise SchemaChanged("ChatGPT search no longer returns JSON") from None

    try:
        return ChatGPTProvider(session, transport=SearchTransport()).search_conversations(query, limit)
    except ProviderError:
        if strict:
            raise
        log.warning("ChatGPT search is unavailable; cached history is retained")
        return []


def _chatgpt_epoch(value) -> float:
    """ChatGPT returns epoch floats in bodies and ISO strings in listings."""
    if value in (None, ""):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _native_projects(sources: tuple[str, ...]):
    # A machine reading only archived Claude history has no projects directory; that is not an error then.
    from one_conv.archive import configured_url
    if "claude" in sources and (PROJECTS_DIR.is_dir() or not configured_url()):
        yield from _claude_iter_projects()
    if "codex" in sources:
        yield from _codex_iter_projects()
    if "cursor" in sources:
        yield from _cursor_iter_projects()
    if "cursor-cli" in sources:
        yield from _cursor_cli_iter_projects()
    if "omp" in sources:
        yield from _omp_iter_projects()
    if "agy" in sources:
        yield from _agy_iter_projects()
    if "chatgpt" in sources:
        yield from _chatgpt_iter_projects()
    yield from _cloud_projects(sources)


ARCHIVE_SYNC_SOURCES = tuple(source for source in SOURCES if source != "corpus")  # Corpus rows are imported copies, never native.


def _archive_state():
    """Archive metadata for this command, listed once; None when no archive is configured or listed.

    When the archive is unreachable, its last listing keeps archived conversations visible;
    opening one then fails with a clear error.
    """
    from one_conv.archive import (LISTING_CACHE, ArchiveError, configured_client, configured_url, listing_record,
                                  read_json, valid_row, write_json)
    context = click.get_current_context(silent=True)
    if context is None:
        return None
    if "archive" not in context.meta:
        url, cache = configured_url(), STATE_DIR / LISTING_CACHE
        client, rows, offline = None, None, None
        try:
            client = configured_client()
            if client:
                listed = list(client.list_conversations())
                # Readers index into these fields; a malformed row is dropped rather than crash every command.
                rows = [row for row in listed if valid_row(row)]
                if len(rows) < len(listed):
                    log.warning("Ignoring %d malformed archive listing rows.", len(listed) - len(rows))
                try:
                    write_json(cache, {"url": url, "listed": time.time(), "rows": rows})
                except OSError as error:
                    log.warning("Could not save the archive listing for offline use: %s", error)
        except ArchiveError as error:
            offline = str(error)
            cached = listing_record(read_json(cache))
            rows = cached["rows"] if cached["url"] == url and cached["listed"] is not None else None
            listed = (f" and the archive's listing from {datetime.fromtimestamp(cached['listed']):%Y-%m-%d %H:%M}"
                      if rows is not None else "")
            log.warning("%s Showing native history%s only.", error, listed)
        context.meta["archive"] = None
        if rows is not None:
            projects = {}
            for row in rows:
                projects.setdefault((row["source"], row["cwd"]), []).append(row)
            context.meta["archive"] = {"client": client, "offline": offline, "rows": rows, "projects": projects,
                                       "manifests": {}, "fields": {}}
    return context.meta["archive"]


ARCHIVE_SYNC_MINUTES = 15


def _archive_sync_minutes():
    value = os.environ.get("ONE_CONV_ARCHIVE_SYNC_MINUTES", str(ARCHIVE_SYNC_MINUTES))
    try:
        minutes = float(value)
    except ValueError:
        minutes = float("nan")
    if not math.isfinite(minutes):
        log.warning("Ignoring ONE_CONV_ARCHIVE_SYNC_MINUTES=%r; syncing every %d minutes.", value, ARCHIVE_SYNC_MINUTES)
        return ARCHIVE_SYNC_MINUTES
    return minutes


def _archive_sync_health(state, minutes):
    """Report a failing sync, or one that has not completed for a day while automatic sync is on.

    `state` is a validated sync record, so a damaged state file degrades to a vaguer warning
    instead of stopping the user's command.
    """
    from one_conv.archive import SYNC_LOG
    from one_conv.live.model import live_home
    # An explicit ONE_CONV_ARCHIVE_URL syncs from commands; otherwise the live bridge runs it and logs there.
    log_path = STATE_DIR / SYNC_LOG if os.environ.get("ONE_CONV_ARCHIVE_URL") else live_home() / "bridge" / SYNC_LOG
    if state["error"] or state["failed"]:
        detail = state["error"] or "; ".join(state["failures"]) or "no details recorded"
        finished = (datetime.fromtimestamp(state["finished"]).strftime("%Y-%m-%d %H:%M")
                    if state["finished"] is not None else "an unknown time")
        log.warning("Archive sync at %s failed: %s (log: %s)", finished, detail, log_path)
    elif minutes > 0 and (state["succeeded"] or state["requested"]) is not None \
            and time.time() - (state["succeeded"] or state["requested"]) > 86400:
        log.warning("Archive sync has not completed in the last day (log: %s)", log_path)


def _archive_sync_in_background():
    """Start a sync when one is due, without waiting; the sync script itself skips if another is running."""
    from one_conv.archive import SYNC_LOG, SYNC_STATE, configured_url, read_json, sync_record, write_json
    if not configured_url():
        return
    minutes, state_path = _archive_sync_minutes(), STATE_DIR / SYNC_STATE
    raw = read_json(state_path)
    state = sync_record(raw)
    _archive_sync_health(state, minutes)
    # The live bridge (`one-conv live serve`) syncs its hub's archive; commands start only an explicit one.
    if not os.environ.get("ONE_CONV_ARCHIVE_URL"):
        return
    if minutes <= 0 or time.time() - (state["started"] or 0) < minutes * 60:
        return
    script = Path(__file__).resolve().parent / "scripts" / "archive-sync.py"
    if not script.is_file():
        log.warning("Could not start archive sync: %s is missing", script)
        return
    sources = [argument for source in ARCHIVE_SYNC_SOURCES for argument in ("--source", source)]
    detached = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                else {"start_new_session": True})
    try:
        # Recorded before starting, so a sync that never runs is reported too.
        write_json(state_path, {**raw, "started": time.time(), "requested": state["requested"] or time.time()})
        output = os.open(STATE_DIR / SYNC_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            subprocess.Popen([sys.executable, str(script), *sources], stdin=subprocess.DEVNULL, stdout=output,
                             stderr=subprocess.STDOUT, **detached)
        finally:
            os.close(output)
    except OSError as error:
        log.warning("Could not start archive sync: %s", error)


def _archive_field(handle, field):
    """One field of the listed revision; reads never transfer original records."""
    from one_conv.archive import ArchiveError
    state = _archive_state()
    client, key, revision = state["client"], handle.archive["key"], handle.archive["revision"]
    if state["offline"]:
        raise click.ClickException(f"{handle.uuid} is stored only in the archive, which is unavailable: {state['offline']}")
    try:
        if key not in state["manifests"]:
            state["manifests"][key] = client.read_conversation(key, revision)
        if (key, field) not in state["fields"]:
            state["fields"][key, field] = client.read_field(state["manifests"][key], field)
    except ArchiveError as error:
        reason = str(error).split(";")[0]  # The upload wording after ";" does not apply to a read.
        raise click.ClickException(f"{handle.uuid} is stored only in the archive and is unavailable: {reason}") from error
    return state["fields"][key, field]


def _iter_all_projects(sources: tuple[str, ...]):
    seen = set()
    for project in _native_projects(sources):
        seen.add((project.source, project.cwd))
        yield project
    archive = _archive_state()
    for row in archive["rows"] if archive else ():
        identity = row["source"], row["cwd"]
        if row["source"] in sources and identity not in seen:
            seen.add(identity)
            yield ProjectHandle(source=row["source"], cwd=row["cwd"], key="archive:" + row["key"])


def _cloud_documents():
    """(path, listing fields) of every saved cloud conversation, read once per command.

    Each document holds a whole transcript; listing reads every one, so a command reads them only once.
    """
    context = click.get_current_context(silent=True)
    if context is not None and "cloud_documents" in context.meta:
        return context.meta["cloud_documents"]
    root = Path(os.environ.get("ONE_CONV_CLOUD_CACHE", str(Path.home() / ".cache/one-conv-cli/cloud")))
    documents = []
    for path in root.glob("*/*.json"):
        if path.name.startswith("."):
            continue
        try:
            document = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if (isinstance(document, dict) and isinstance(document.get("turns"), list)
                and isinstance(document.get("cwd"), str) and isinstance(document.get("session"), str)
                and document.get("source") in (*CLOUD_SOURCES, "chatgpt")):
            documents.append((path, {field: document.get(field) for field in ("source", "cwd", "session", "title")}))
    if context is not None:
        context.meta["cloud_documents"] = documents
    return documents


def _cloud_projects(sources):
    if not set(sources) & {*CLOUD_SOURCES, "chatgpt"}:
        return
    seen = set()
    for _, document in _cloud_documents():
        source, cwd = document["source"], document["cwd"]
        if source in sources and (source, cwd) not in seen:
            seen.add((source, cwd))
            yield ProjectHandle(source=source, cwd=cwd, key="cloud:" + cwd)


def _cloud_sessions(project):
    handles = []
    for path, doc in _cloud_documents():
        if doc["source"] == project.source and doc["cwd"] == project.cwd:
            handles.append(SessionHandle(source=project.source, uuid=doc["session"],
                project_cwd=project.cwd, mtime=path.stat().st_mtime, path=path,
                title_hint=doc.get("title")))
    return sorted(handles, key=lambda row: row.mtime, reverse=True)


def _native_project_sessions(project: ProjectHandle) -> list[SessionHandle]:
    if project.key.startswith("archive:"):
        return []
    if project.key.startswith("cloud:"):
        return _cloud_sessions(project)
    if project.source == "claude":
        return _claude_project_sessions(project)
    if project.source == "codex":
        return _codex_project_sessions(project)
    if project.source == "cursor":
        return _cursor_project_sessions(project)
    if project.source == "cursor-cli":
        return _cursor_cli_project_sessions(project)
    if project.source == "omp":
        return _omp_project_sessions(project)
    if project.source == "agy":
        return _agy_project_sessions(project)
    if project.source == "chatgpt":
        return _chatgpt_project_sessions(project)
    return []


def _record_locator(handle: SessionHandle) -> str:
    """Which of a session's native records a handle reads; Codex subagent rollouts share their
    parent's session ID. File names stay the same across machines and when Codex archives a session,
    and without `.zst` also when it compresses one."""
    if handle.archive:
        return handle.archive["locator"]
    return rollout.plain_path(handle.path).name if handle.path else handle.uuid


def _record_identity(handle: SessionHandle) -> tuple[str, str, str, str]:
    return handle.source, handle.project_cwd, handle.uuid, _record_locator(handle)


def _recency_order(handle: SessionHandle) -> tuple[float, tuple[str, str, str, str]]:
    # Providers stamp some conversations with identical times; the identity keeps their order the same
    # whether a conversation is read from native files or from the archive.
    return handle.mtime, _record_identity(handle)


def _archive_handle(row: dict) -> SessionHandle:
    return SessionHandle(source=row["source"], uuid=row["session"], project_cwd=row["cwd"], mtime=row["mtime"],
                         title_hint=row["summary"]["title"], unread_native=row["unread_native"], archive=row)


# Live sessions are addressed NODE/harness:id across machines; a bare harness:id is this machine's.
LIVE_ADDRESS = re.compile(r"(?:(?P<node>[a-z0-9][a-z0-9-]{0,31})/)?(?P<harness>claude|codex|omp|cursor|agy):"
                          r"(?P<session>[A-Za-z0-9][A-Za-z0-9._-]{0,127})")
HARNESS_SOURCES = {"claude": ("claude",), "codex": ("codex",), "omp": ("omp",), "cursor": ("cursor", "cursor-cli"),
                   "agy": ("agy",)}
SOURCE_HARNESS = {source: harness for harness, sources in HARNESS_SOURCES.items() for source in sources}


def _this_node() -> str | None:
    """This machine's node name on its live hub, read once per command; None without a hub."""
    context = click.get_current_context(silent=True)
    if context is not None and "this_node" in context.meta:
        return context.meta["this_node"]
    from one_conv.live import hubclient
    try:
        hub = hubclient.configured()
    except hubclient.HubRefused:
        hub = None
    node = hub.node if hub else None
    if context is not None:
        context.meta["this_node"] = node
    return node


def _handle_address(handle: SessionHandle) -> str | None:
    """The live address naming this conversation on every machine, or None for non-agent sources."""
    from one_conv.archive import NODE_NAME
    harness = SOURCE_HARNESS.get(handle.source)
    if harness is None:
        return None
    node = handle.archive.get("origin") if handle.archive else _this_node()
    if not (isinstance(node, str) and NODE_NAME.fullmatch(node)):
        return f"{harness}:{handle.uuid}"  # No hub, or an archive copy uploaded under an installation ID.
    return f"{node}/{harness}:{handle.uuid}"


def _address_handle(address: str) -> SessionHandle:
    """Resolve NODE/harness:id: native history when NODE is this machine, else the archive's copy from NODE."""
    from one_conv.archive import NODE_NAME
    match = LIVE_ADDRESS.fullmatch(address)
    node, sources, session = match["node"], HARNESS_SOURCES[match["harness"]], match["session"]
    here = _this_node()
    origin = node or here
    newest: dict[tuple[str, str, str, str], SessionHandle] = {}
    if node is None or here is None or node == here:
        for project in _native_projects(sources):
            for handle in _native_project_sessions(project):
                if handle.uuid.startswith(session):
                    newest[_record_identity(handle)] = handle
    archive = _archive_state()
    for row in archive["rows"] if archive else ():
        uploader = row.get("origin")
        # A bare harness:id also covers copies uploaded under an installation ID rather than a node name.
        owned = origin in (None, uploader) or (node is None and not NODE_NAME.fullmatch(str(uploader)))
        if row["source"] in sources and row["session"].startswith(session) and owned:
            handle = _archive_handle(row)
            existing = newest.get(_record_identity(handle))
            if not existing or existing.mtime < handle.mtime:
                newest[_record_identity(handle)] = handle
    if not newest:
        where = "this machine" if node is None or node == here else f"the archive for node {node}"
        hint = "" if archive else " (no archive is configured: run `one-conv live serve` against a relay)"
        raise click.ClickException(f"No conversation {address} on {where}{hint}.")
    # A full id names one conversation even when longer ids (e.g. `<id>.orphaned-...` copies) share it as a prefix.
    exact = {key: handle for key, handle in newest.items() if handle.uuid == session}
    newest = exact or newest
    if len({handle.uuid for handle in newest.values()}) > 1:
        choices = ", ".join(sorted({handle.uuid for handle in newest.values()})[:10])
        raise click.ClickException(f"Several conversations match {address}; use the full id: {choices}")
    return max(newest.values(), key=_recency_order)


def _around_index(turns: list[dict], around: str) -> int:
    """The turn nearest an ISO time, or else the first whose text contains `around` (a live message id)."""
    moment = _parse_iso_ts(around)
    if moment is not None:
        stamped = [(abs(stamp - moment), index) for index, turn in enumerate(turns)
                   if (stamp := _parse_iso_ts(turn["ts"])) is not None]
        if not stamped:
            raise click.ClickException("This conversation's turns carry no timestamps; use text with --around.")
        return min(stamped)[1]
    needle = around.casefold()
    for index, turn in enumerate(turns):
        if needle in turn["text"].casefold():
            return index
    raise click.ClickException(f"No turn contains {around!r}; with --raw, tool calls and thinking are searched too.")


def _project_sessions(project: ProjectHandle) -> list[SessionHandle]:
    native = _native_project_sessions(project)
    archive = _archive_state()
    rows = archive["projects"].get((project.source, project.cwd), ()) if archive else ()
    if not rows:
        return native
    # Machines or reset state directories can upload one record under several origins; show its newest copy.
    by_record = {_record_identity(h): h for h in native}
    for row in rows:
        handle = _archive_handle(row)
        existing = by_record.get(_record_identity(handle))
        if not existing or existing.mtime < handle.mtime:
            by_record[_record_identity(handle)] = handle
    return sorted(by_record.values(), key=_recency_order, reverse=True)


def _handle_iter_turns(handle: SessionHandle, include_subagents: bool) -> list[Turn]:
    if handle.archive:
        rows = _archive_field(handle, "turns_with_subagents") if include_subagents else None
        return [Turn(**row) for row in (rows if rows is not None else _archive_field(handle, "turns"))]
    if handle.source in CLOUD_SOURCES or (handle.source == "chatgpt" and handle.path.parent.parent == Path(os.environ.get("ONE_CONV_CLOUD_CACHE", str(Path.home() / ".cache/one-conv-cli/cloud")))):
        rows = json.loads(handle.path.read_text()).get("turns", [])
        return [Turn(ts=row.get("ts") or "", role=row.get("role") or "user",
                     blocks=(row["content_blocks"] if handle.source in CLAUDE_BLOCK_SOURCES
                             and row.get("content_blocks") else
                             [{"type": "text", "text": row.get("text") or
                               json.dumps(row.get("content_blocks") or [], ensure_ascii=False)}]))
                for row in rows if row.get("role") != "structure" and
                (row.get("text") or row.get("content_blocks"))]
    if handle.source == "claude":
        return list(_iter_turns(handle.path, include_subagents=include_subagents))
    if handle.source == "codex":
        return list(_codex_iter_turns(handle.path))
    if handle.source == "cursor":
        return _cursor_iter_turns(handle.composer_id)
    if handle.source == "cursor-cli":
        return _cursor_cli_iter_turns(handle.path)
    if handle.source == "omp":
        return list(_omp_iter_turns(handle.path))
    if handle.source == "agy":
        return list(_agy_iter_turns(handle.path))
    if handle.source == "chatgpt":
        return _chatgpt_iter_turns(handle.path)
    return []


def _handle_token_total(handle: SessionHandle) -> int | None:
    if handle.archive:
        return handle.archive["summary"]["tokens"]
    if handle.source == "claude":
        return _claude_session_tokens(handle.path)
    if handle.source == "codex":
        return _codex_session_tokens(handle.path)
    if handle.source == "cursor":
        return _cursor_session_tokens(handle.composer_id)
    if handle.source == "omp":
        return _omp_session_tokens(handle.path)
    if handle.source == "agy":
        return _agy_session_tokens(handle.path)
    return None


def _handle_drop_noise(handle: SessionHandle, turns: list[Turn]) -> list[Turn]:
    if handle.source in CLAUDE_BLOCK_SOURCES:
        # Provider block types distinguish conversation prose from tool traffic.
        return [turn for turn in turns if _render_turn(turn, raw=False) is not None]
    if handle.source == "claude":
        return _drop_tool_injected_followups(turns)
    if handle.source == "codex":
        return _codex_drop_noise(turns)
    return turns  # cursor, cursor-cli: turns are already clean user/assistant, no known noise pattern


def _handle_rendered_turns(handle: SessionHandle, raw: bool, include_subagents: bool, limit: int) -> list[dict]:
    turns = _handle_iter_turns(handle, include_subagents)
    if not raw:
        turns = _handle_drop_noise(handle, turns)
    if limit:
        turns = turns[-limit:]
    out = []
    for t in turns:
        rendered = _render_turn(t, raw=raw)
        if rendered is None:
            continue
        out.append({"ts": t.ts, "role": t.role, "text": rendered})
    return out


def _handle_title(handle: SessionHandle, max_len: int = 100) -> str:
    if handle.title_hint:
        title = handle.title_hint.strip()
        return title[: max_len - 1] + "…" if len(title) > max_len else title
    turns = _handle_drop_noise(handle, _handle_iter_turns(handle, include_subagents=False))
    for t in turns:
        if t.role != "user":
            continue
        rendered = _render_turn(t, raw=False)
        if rendered:
            title = rendered.replace("\n", " ").strip()
            return title[: max_len - 1] + "…" if len(title) > max_len else title
    return "(untitled thread)"


def _read_state_key(handle: SessionHandle) -> str:
    # "claude" keeps its original bare-uuid key (backward compatible with
    # anyone's existing read-state.json); other sources get a prefix so a
    # theoretical uuid collision across backends can never cross-contaminate.
    return handle.uuid if handle.source == "claude" else f"{handle.source}:{handle.uuid}"


def _handle_is_unread(handle: SessionHandle, state: dict) -> bool:
    if handle.source == "cursor":
        return bool(handle.unread_native)
    mark = state.get(_read_state_key(handle))
    return mark is None or handle.mtime > mark


def _handle_mark_read(handle: SessionHandle, state: dict) -> None:
    if handle.source == "cursor":
        return  # Cursor tracks its own unread state; never write to its db
    state[_read_state_key(handle)] = handle.mtime


def _handle_summary(handle: SessionHandle, read_state: dict) -> dict:
    if handle.archive:
        return {**handle.archive["summary"], "unread": _handle_is_unread(handle, read_state)}
    turns = _handle_drop_noise(handle, _handle_iter_turns(handle, include_subagents=False))
    return {
        "uuid": handle.uuid,
        "source": handle.source,
        "cwd": handle.project_cwd,
        "start": turns[0].ts if turns else "",
        "end": turns[-1].ts if turns else "",
        "turns": len(turns),
        "tokens": _handle_token_total(handle),
        "title": _handle_title(handle),
        "unread": _handle_is_unread(handle, read_state),
    }


def _project_summary_handle(project: ProjectHandle, read_state: dict) -> dict:
    sessions = _project_sessions(project)
    last_mtime = max((h.mtime for h in sessions), default=0)  # Some providers list sessions unsorted.
    return {
        "source": project.source,
        "cwd": project.cwd,
        "threads": len(sessions),
        "unread": sum(1 for h in sessions if _handle_is_unread(h, read_state)),
        "last_active": datetime.fromtimestamp(last_mtime).strftime("%Y-%m-%d %H:%M") if last_mtime else "?",
        "last_active_epoch": last_mtime,
    }


def _resolve_projects(
    query: str, match: int, sources: tuple[str, ...], as_json: bool = False
) -> list[ProjectHandle]:
    """Like `_resolve_one_project` but source-aware, and — this is the whole
    point of unifying — when a query exactly names one real directory that
    exists under more than one source, resolves to *all* of them at once
    (e.g. a repo you've driven with both Claude Code and Codex): every
    command downstream then merges their threads into one recency-sorted
    list, tagged by source.
    """
    needle = query.lower()
    candidates = [p for p in _iter_all_projects(sources) if needle in p.cwd.lower()]
    if not candidates:
        raise click.ClickException(f"No project matches {query!r}.")

    def _recency(p: ProjectHandle) -> float:
        return max((h.mtime for h in _project_sessions(p)), default=0)

    candidates.sort(key=_recency, reverse=True)

    if match:
        if match < 1 or match > len(candidates):
            raise click.ClickException(f"--match {match} out of range (1..{len(candidates)}).")
        return [candidates[match - 1]]

    exact_cwds = {p.cwd for p in candidates if Path(p.cwd).name.lower() == needle}
    if len(exact_cwds) == 1:
        (only_cwd,) = exact_cwds
        return [p for p in candidates if p.cwd == only_cwd]

    if len(candidates) == 1:
        return candidates

    state = _load_read_state()
    shown = [(i, p, _project_summary_handle(p, state)) for i, p in enumerate(candidates[:20], 1)]
    if as_json:
        # A --json caller parses stdout, so the ambiguity is reported there as an object.
        click.echo(json.dumps({
            "error": "ambiguous",
            "query": query,
            "total": len(candidates),
            "matches": [
                {"n": i, "source": p.source, "cwd": summary["cwd"], "threads": summary["threads"]}
                for i, p, summary in shown
            ],
            "hint": "re-run with --match N",
        }, ensure_ascii=False))
        raise SystemExit(1)
    click.echo(f"Multiple projects match {query!r} — pick with --match N:", err=True)
    for i, p, summary in shown:
        click.echo(f"  {i}. [{p.source}] {summary['cwd']}  ({summary['threads']} threads)", err=True)
    raise SystemExit(1)


def _all_sessions_for(projects: list[ProjectHandle]) -> list[SessionHandle]:
    # Two project directories can resolve to one cwd; each merges that cwd's archived copies.
    newest: dict[tuple[str, str, str, str], SessionHandle] = {}
    for p in projects:
        for h in _project_sessions(p):
            identity = _record_identity(h)
            if identity not in newest or h.mtime > newest[identity].mtime:
                newest[identity] = h
    return sorted(newest.values(), key=_recency_order, reverse=True)


def _pick_session_handle(handles: list[SessionHandle], session_uuid: str | None, nth: int) -> SessionHandle:
    if session_uuid:
        matches = [h for h in handles if h.uuid.startswith(session_uuid)]
        if not matches:
            raise click.ClickException(f"No thread {session_uuid!r} in this project.")
        return matches[0]
    if nth < 1 or nth > len(handles):
        raise click.ClickException(f"--nth {nth} out of range (1..{len(handles)}).")
    return handles[nth - 1]


# ---------------------------------------------------------------------------
# Read/unread tracking (local to this CLI — see STATE_DIR/READ_STATE_FILE)
# ---------------------------------------------------------------------------


def _load_read_state() -> dict:
    """{session_uuid: last-read mtime (epoch float)}."""
    if not READ_STATE_FILE.is_file():
        return {}
    try:
        return json.loads(READ_STATE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _save_read_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = READ_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(READ_STATE_FILE)  # atomic — a crash mid-write can't corrupt it


def _mark_read(path: Path, state: dict) -> None:
    """Record `path` as read up to its current mtime. Caller owns loading and
    saving `state` so a batch of marks (`unread --mark-all-read`) writes once."""
    state[path.stem] = path.stat().st_mtime


def _is_unread(path: Path, state: dict) -> bool:
    """Unread by default (never opened via `read`/marked read) — same as a
    message you've never opened. New activity (a bigger mtime) since the last
    mark makes it unread again."""
    mark = state.get(path.stem)
    return mark is None or path.stat().st_mtime > mark


def _project_summary(project_dir: Path, read_state: dict | None = None) -> dict:
    files = _session_files(project_dir)
    last_mtime = files[0].stat().st_mtime if files else 0
    state = read_state if read_state is not None else _load_read_state()
    return {
        "cwd": _project_cwd(project_dir),
        "dir": project_dir.name,
        "threads": len(files),
        "unread": sum(1 for f in files if _is_unread(f, state)),
        "last_active": datetime.fromtimestamp(last_mtime).strftime("%Y-%m-%d %H:%M")
        if last_mtime
        else "?",
        "last_active_epoch": last_mtime,
    }


def _match_projects(query: str) -> list[Path]:
    needle = query.lower()
    return sorted(
        (
            d
            for d in _iter_project_dirs()
            if needle in _project_cwd(d).lower() or needle in d.name.lower()
        ),
        key=lambda d: _session_files(d)[0].stat().st_mtime,
        reverse=True,
    )


def _resolve_one_project(query: str, match: int) -> Path:
    candidates = _match_projects(query)
    if not candidates:
        raise click.ClickException(f"No project matches {query!r}.")
    if len(candidates) > 1 and not match:
        # A query like "myproject" substring-matches every nested project
        # under it (worktrees, subpackages, ...) as well as the project itself. If
        # exactly one candidate's own directory is *named* the query (its
        # cwd's last path component, case-insensitive), that's unambiguously
        # "the" project the user meant — auto-pick it instead of forcing
        # --match every time an outer project has children that also match.
        exact = [d for d in candidates if Path(_project_cwd(d)).name.lower() == query.lower()]
        if len(exact) == 1:
            return exact[0]
        click.echo(f"Multiple projects match {query!r} — pick with --match N:", err=True)
        for i, d in enumerate(candidates[:20], 1):
            summary = _project_summary(d)
            click.echo(f"  {i}. {summary['cwd']}  ({summary['threads']} threads)", err=True)
        raise SystemExit(1)
    return candidates[match - 1 if match else 0]


def _pick_session_from_files(
    files: list[Path], session_uuid: str | None, nth: int
) -> Path:
    """--session (exact UUID/prefix) or --nth (1 = most recent) within an
    already-resolved project's session files."""
    if session_uuid:
        matches = [f for f in files if f.stem.startswith(session_uuid)]
        if not matches:
            raise click.ClickException(f"No session {session_uuid!r} in this project.")
        return matches[0]
    if nth < 1 or nth > len(files):
        raise click.ClickException(f"--nth {nth} out of range (1..{len(files)}).")
    return files[nth - 1]


def _resolve_one_session(
    query: str, match: int, nth: int, session_uuid: str | None
) -> Path:
    """Shared by `fork`/`send`: project QUERY + --match, then --session (exact
    UUID/prefix) or --nth (1 = most recent, the default)."""
    project = _resolve_one_project(query, match)
    return _pick_session_from_files(_session_files(project), session_uuid, nth)


def _print_thread_rows(
    results: list[dict], show_cwd: bool, show_unread_mark: bool, show_source: bool = False
) -> None:
    """One column-aligned line per thread — shared by every list-style
    command (`read`, `unread`, `find`) so their output lines up the same way
    regardless of how varied the turn counts or cwd lengths in this batch are."""
    if not results:
        return
    turns_width = max(len(str(s["turns"])) for s in results)
    tokens_width = max(len(_format_tokens(s.get("tokens"))) for s in results)
    cwd_width = max(len(s.get("account_label") or s["cwd"]) for s in results) if show_cwd else 0
    source_width = max(len(s["source"]) for s in results) if show_source else 0
    for s in results:
        last = s["end"] or s["start"]
        mark = ("● " if s.get("unread") else "  ") if show_unread_mark else ""
        turns = f"{s['turns']:>{turns_width}} turns"
        tokens = f"{_format_tokens(s.get('tokens')):>{tokens_width}} tok"
        cwd = f"{s.get('account_label') or s['cwd']:<{cwd_width}}  " if show_cwd else ""
        source = f"[{s['source']:<{source_width}}]  " if show_source else ""
        click.echo(f"{mark}{_local_ts(last)}  {source}{cwd}[{s['uuid'][:8]}]  ({turns}, {tokens})  {s['title']}")


def _print_handle_list(cwd_label: str, handles: list[SessionHandle], as_json: bool, show_source: bool) -> None:
    """The channel's top-level view: one line per thread (its anchor), no
    content — bare `read`'s output."""
    state = _load_read_state()
    out = [_handle_summary(h, state) for h in handles]
    if as_json:
        click.echo(json.dumps(out, ensure_ascii=False))
        return
    click.echo(f"# {cwd_label} — {len(out)} thread(s), most recently active first\n")
    _print_thread_rows(out, show_cwd=False, show_unread_mark=True, show_source=show_source)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


from one_conv.namespaces import (LOCAL_SOURCES, NamespaceRoot, SourceChoice, hidden_alias, install as install_namespaces,
                                  selected_sources)
from one_conv.cloud_send import register_accounts as _register_cloud_accounts
from one_conv import handoff, update_check


@click.group(cls=NamespaceRoot, context_settings={"help_option_names": ["-h", "--help"]},
             epilog="\b\nExamples:\n  one-conv cloud --help\n  one-conv local --help\n\nLegacy top-level commands remain available as compatibility aliases.")
def cli() -> None:
    """Read conversation history from cloud products or local agent tools."""
    _archive_sync_in_background()
    _show_update_notice()


# Hooks and daemons have no reader for stderr; the MCP server puts the notice in its instructions.
_NO_UPDATE_NOTICE = {"mcp", "update", "cursor-hook", "agy-hook", "serve", "bridge"}


def _show_update_notice() -> None:
    if _NO_UPDATE_NOTICE & set(sys.argv[1:]):
        return
    text = update_check.cli_notice(STATE_DIR)
    if text:
        click.echo(text, err=True)


_SOURCE_OPTION = click.option(
    "--source",
    "source_filter",
    type=SourceChoice(SOURCES),
    help="Restrict to one source (default: claude + codex + cursor + cursor-cli + omp + agy + chatgpt, all at once).",
)


@cli.command(epilog="\b\nExamples:\n  one-conv chats --limit 10\n  one-conv chats --source codex --json")
@_SOURCE_OPTION
@click.option("--limit", default=30, help="Number of projects to list.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def chats(source_filter: str | None, limit: int, as_json: bool, conversations: bool = False) -> None:
    """List projects (channels) across every source, most recently active first."""
    sources = selected_sources(source_filter, SOURCES)
    state = _load_read_state()
    if conversations:
        handles = _all_sessions_for(list(_iter_all_projects(sources)))
        rows = [_handle_summary(handle, state) for handle in handles]
        cached_labels = {account.get("account_id"): account.get("email")
                         for account in _chatgpt_cached_accounts()}
        # Labels are presentation metadata; account IDs remain stable cache keys.
        for handle, row in zip(handles, rows):
            if handle.archive:
                row["account_label"] = handle.archive["account_label"]
            elif handle.path and handle.path.suffix == ".json":
                try:
                    row["account_label"] = json.loads(handle.path.read_text()).get("account_label")
                except (OSError, ValueError, AttributeError):
                    row["account_label"] = None
            if not row.get("account_label"):
                account_id = row["cwd"].partition(":")[2] or row["cwd"]
                row["account_label"] = (cached_labels.get(account_id)
                                        if row["source"] in ("chatgpt", "codex-cloud") else None) or account_id
        # Provider timestamps reflect activity; cache file times reflect downloads.
        rows.sort(key=lambda row: row["end"] or row["start"], reverse=True)
        rows = rows[:limit] if limit else rows
        if as_json:
            click.echo(json.dumps(rows, ensure_ascii=False))
        else:
            _print_thread_rows(rows, show_cwd=True, show_unread_mark=True, show_source=True)
            click.echo("● Unread in one-conv (independent of the provider's read status).", err=True)
            click.echo("Read a conversation: one-conv cloud read ID", err=True)
        return
    click.echo("Scanning saved local history…", err=True)
    projects = sorted(
        (_project_summary_handle(p, state) for p in _iter_all_projects(sources)),
        key=lambda s: s["last_active_epoch"],
        reverse=True,
    )[:limit]
    if as_json:
        click.echo(json.dumps(projects, ensure_ascii=False))
        return
    for p in projects:
        unread = f", {p['unread']} unread" if p["unread"] else ""
        click.echo(f"{p['last_active']}  [{p['source']}]  {p['cwd']}  ({p['threads']} threads{unread})")


@cli.command(epilog="\b\nExamples:\n  one-conv read PROJECT --source claude --json\n  one-conv read PROJECT --expand --limit 2")
@click.argument("query")
@_SOURCE_OPTION
@click.option("--expand", is_flag=True, help="Show every thread's full content instead of just its anchor.")
@click.option("--limit", default=0, help="Cap on threads shown (0 = no cap).")
@click.option("--match", default=0, help="Pick the Nth matching project (1-based).")
@click.option("--raw", is_flag=True, help="With --expand: include thinking blocks and tool calls/results.")
@click.option("--include-subagents", is_flag=True, help="With --expand: include forked subagent turns (claude only).")
@click.option("--no-mark-read", is_flag=True, help="With --expand: don't mark the threads shown as read.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def read(
    query: str,
    source_filter: str | None,
    expand: bool,
    limit: int,
    match: int,
    raw: bool,
    include_subagents: bool,
    no_mark_read: bool,
    as_json: bool,
) -> None:
    """Read the project (channel) matching QUERY — a project IS a channel, a
    session IS a thread (its anchor = first turn, plus every turn tied to it).
    Searches claude + codex + cursor at once unless --source narrows it; a
    query that exactly names one real directory merges every source's
    threads for it into one recency-sorted list, tagged by source.

    Bare: every thread's anchor (title, turn count, timestamp), most recently
    active first — the channel's top-level view, nothing expanded. `--expand`
    inlines every thread's full content instead — exactly Slack's
    `read`/`--expand-thread`. To read exactly one thread in full, use
    `thread QUERY` (Slack's `thread <channel> <ts>`), not this command.
    """
    sources = selected_sources(source_filter, SOURCES)
    projects = _resolve_projects(query, match, sources, as_json)
    sessions = _all_sessions_for(projects)
    session_subset = sessions[:limit] if limit else sessions
    show_source = len({p.source for p in projects}) > 1 or len(sources) > 1

    if not expand:
        cwd_label = projects[0].cwd if len(projects) == 1 else f"{len(projects)} projects matching {query!r}"
        _print_handle_list(cwd_label, session_subset, as_json, show_source)
        return

    state = _load_read_state()
    threads_out = []
    for h in session_subset:
        turns = _handle_rendered_turns(h, raw, include_subagents, limit=0)
        if not no_mark_read:
            _handle_mark_read(h, state)
        threads_out.append({
            "source": h.source,
            "session": h.uuid,
            "cwd": h.project_cwd,
            "title": _handle_title(h),
            "tokens": _handle_token_total(h),
            "turns": turns,
        })
    if not no_mark_read:
        _save_read_state(state)

    if as_json:
        click.echo(json.dumps(threads_out, ensure_ascii=False))
        return
    for t in threads_out:
        click.echo(f"## [{t['source']}] thread {t['session']} — {t['title']} — {len(t['turns'])} turns, {_format_tokens(t['tokens'])} tok\n")
        for m in t["turns"]:
            click.echo(f"{_local_ts(m['ts'])}  {m['role']}: {m['text']}\n")


@cli.command(epilog="\b\nExamples:\n  one-conv thread PROJECT --source claude --no-mark-read --json\n  one-conv thread PROJECT --around 2026-10-27T10:00:00Z --context 3")
@click.argument("query")
@_SOURCE_OPTION
@click.option("--session", "session_uuid", help="Read exactly this thread in full (session UUID or prefix).")
@click.option("--nth", default=1, help="Which thread to read, 1 = most recent (default).")
@click.option("--match", default=0, help="Pick the Nth matching project (1-based).")
@click.option("--limit", default=0, help="Only show the last N turns (0 = all).")
@click.option("--around", help="Center on the turn nearest this ISO time, or the first turn containing this text (e.g. a live message id).")
@click.option("--context", "context_turns", default=5, show_default=True, type=click.IntRange(min=0),
              help="With --around: turns shown before and after it.")
@click.option("--raw", is_flag=True, help="Include thinking blocks and tool calls/results.")
@click.option("--include-subagents", is_flag=True, help="Include forked subagent turns (claude only).")
@click.option("--no-mark-read", is_flag=True, help="Don't mark this thread as read.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def thread(
    query: str,
    source_filter: str | None,
    session_uuid: str | None,
    nth: int,
    match: int,
    limit: int,
    raw: bool,
    include_subagents: bool,
    no_mark_read: bool,
    as_json: bool,
    direct_query: bool = False,
    around: str | None = None,
    context_turns: int = 5,
) -> None:
    """Read one thread in full, from the project matching QUERY — Slack's
    `thread <channel> <ts>`, with a UUID/--nth position standing in for
    Slack's message ts since a session has no natural timestamp handle.
    Searches claude + codex + cursor at once unless --source narrows it; when
    a query merges threads from multiple sources (see `read`), --nth ranks
    across all of them by recency together.

    Defaults to the most recently active thread; pick another with --nth
    (2 = the one before, ...) or target an exact --session UUID. Marks it
    read (see `unread`) unless --no-mark-read is passed.

    QUERY may instead be a live address, NODE/harness:id (harness claude,
    codex, omp, cursor or agy), as `one-conv live ls` and message envelopes show
    it: read from this machine's history when NODE is this machine, and from
    the live hub's archive otherwise. `--around` narrows the output to the
    turns around a time or a message.
    """
    sources = selected_sources(source_filter, SOURCES)
    if around is not None and limit:
        raise click.UsageError("--around picks its own window; drop --limit.")
    address_match = None if direct_query else LIVE_ADDRESS.fullmatch(query)
    if address_match and session_uuid:
        raise click.UsageError("A live address names one conversation; drop --session.")
    if address_match:
        handle = _address_handle(query)
    elif direct_query:
        sessions = _all_sessions_for(list(_iter_all_projects(sources)))
        # Displayed ID prefixes resolve before titles, independent of account groups.
        matches = [handle for handle in sessions if handle.uuid.startswith(query)]
        if not matches:
            matches = [handle for handle in sessions if _handle_title(handle).casefold() == query.casefold()]
        if not matches:
            matches = [handle for handle in sessions if query.casefold() in _handle_title(handle).casefold()]
        if not matches:
            raise click.ClickException(f"No saved conversation matches {query!r}. Run one-conv cloud chats --refresh.")
        if len(matches) != 1:
            choices = "; ".join(f"{handle.uuid} [{handle.source}] {_handle_title(handle)}" for handle in matches[:10])
            raise click.ClickException(f"Several conversations match {query!r}; use a longer ID: {choices}")
        handle = matches[0]
    else:
        projects = _resolve_projects(query, match, sources, as_json)
        sessions = _all_sessions_for(projects)
        handle = _pick_session_handle(sessions, session_uuid, nth)
    out = _handle_rendered_turns(handle, raw, include_subagents, limit)
    anchor = None
    if around is not None:
        anchor = _around_index(out, around)
        start = max(0, anchor - context_turns)
        out, anchor = out[start:anchor + context_turns + 1], anchor - start
    title = _handle_title(handle)
    tokens = _handle_token_total(handle)
    address = _handle_address(handle)

    if not no_mark_read:
        state = _load_read_state()
        _handle_mark_read(handle, state)
        _save_read_state(state)

    if as_json:
        document = {"source": handle.source, "session": handle.uuid, "cwd": handle.project_cwd, "title": title,
                    "tokens": tokens, "turns": out}
        if address:
            document["address"] = address
        if anchor is not None:
            document["anchor"] = anchor  # Index in `turns` of the turn --around named.
        click.echo(json.dumps(document, ensure_ascii=False))
        return
    label = f" — {address}" if address else ""
    click.echo(f"# [{handle.source}] {handle.project_cwd} — thread {handle.uuid}{label} — {title} — {len(out)} turns, {_format_tokens(tokens)} tok\n")
    for index, m in enumerate(out):
        marker = ">> " if index == anchor else ""
        click.echo(f"{marker}{_local_ts(m['ts'])}  {m['role']}: {m['text']}\n")


def _sessions_for_scope(project_query: str | None, sources: tuple[str, ...]) -> list[SessionHandle]:
    """Every session across the matching projects (or every project in scope,
    if no query) — recency-sorted, merged across sources. Shared by
    `search`/`find`/`unread`, which (unlike `read`/`thread`) operate over a
    whole scope rather than resolving to one specific project."""
    if project_query:
        needle = project_query.lower()
        projects = [p for p in _iter_all_projects(sources) if needle in p.cwd.lower()]
    else:
        projects = list(_iter_all_projects(sources))
    return _all_sessions_for(projects)


def _online_search(text: str, limit: int, project_query: str | None = None) -> list[dict]:
    """Online hits use the same result shape as local turns, without a preceding sync."""
    rows = []
    try:
        accounts = list(_chatgpt_accounts())
        if not accounts:
            log.warning("No online ChatGPT account is available without authorization; showing local history")
        for auth in accounts:
            cwd = f"chatgpt:{auth['email']}"
            if project_query and project_query.lower() not in cwd.lower():
                continue
            try:
                hits = _chatgpt_remote_search(auth["session"], text, limit, strict=True)
            except Exception:
                log.warning("Online search is incomplete for one connected account; local results are preserved")
                continue
            for hit in hits:
                rows.append({"source": "chatgpt", "cwd": cwd, "session": hit.get("conversation_id") or "",
                             "role": "match", "text": _chatgpt_clean((hit.get("payload") or {}).get("snippet") or hit.get("title") or ""),
                             "ts": datetime.fromtimestamp(_chatgpt_epoch(hit.get("update_time")), tz=timezone.utc).isoformat() if hit.get("update_time") else ""})
    except Exception:
        log.warning("Online account discovery is unavailable; local results are preserved")
    return rows


def _exact_search(needle, sessions, sources, candidates, limit):
    """The first `limit` turns holding `needle` as a substring, in session order, prefiltered without parsing."""
    from one_conv.ranking import snippet
    # bytes.lower() folds only ASCII, so a non-ASCII needle skips the raw-bytes prefilter.
    probe = needle.encode("utf-8") if needle.isascii() else None
    cursor_ids = None
    if "cursor" in sources:
        # None means Cursor is not installed, so nothing filters its (absent) sessions.
        cursor_ids = _cursor_composer_ids_matching(needle)
    results = []
    for h in sessions:
        if not h.archive and h.source in ("claude", "codex", "omp", "agy") and probe:
            with _up_to_damage(h.path), rollout.open_transcript(h.path) as f:
                # A compressed session can be many times its size on disk, so it is never held whole.
                blocks = f if rollout.is_compressed(h.path) else (f.read(),)
                if not any(probe in block.lower() for block in blocks):
                    continue
        elif not h.archive and h.source == "cursor" and cursor_ids is not None and h.composer_id not in cursor_ids:
            continue
        if h.archive and h.archive["key"] not in candidates:
            continue
        try:
            turns = _handle_iter_turns(h, include_subagents=False)
        except click.ClickException as error:  # One unreadable archived conversation must not hide the rest.
            log.warning("%s: %s", h.uuid, error.message)
            continue
        for turn in turns:
            rendered = _render_turn(turn, raw=False)
            if not rendered or needle not in rendered.lower():
                continue
            results.append(_search_row(h, turn.ts, turn.role, snippet(rendered, [needle])))
            if len(results) >= limit:
                return results
    return results


def _search_row(handle, ts, role, text):
    row = {"ts": ts, "source": handle.source, "cwd": handle.project_cwd, "session": handle.uuid,
           "role": role, "text": text}
    address = _handle_address(handle)
    if address:
        row["address"] = address
    return row


SEARCH_INDEX = "search-index.sqlite"
# Turns are embedded and stored in batches, so an interrupted first semantic search keeps its progress.
EMBED_BATCH = 2000


def _semantic_model():
    """The local embedding model, downloaded once into the state directory ($ONE_CONV_SEMANTIC_MODEL overrides it)."""
    from one_conv import semantic
    directory = os.environ.get("ONE_CONV_SEMANTIC_MODEL")
    if not directory:
        try:
            directory = semantic.fetch(STATE_DIR / "models" / semantic.MODEL.split("/")[1] / semantic.REVISION)
        except OSError as error:
            raise click.ClickException(f"Could not download the semantic search model {semantic.MODEL}: {error}") from None
    return semantic.StaticModel(directory)


def _embed_pending(index, model, keys):
    """Embed the turns of sessions `keys` that have none yet."""
    pending = index.unembedded(keys)
    if len(pending) > EMBED_BATCH:
        log.warning("Embedding %d turns for semantic search; later searches embed only new turns.", len(pending))
    for start in range(0, len(pending), EMBED_BATCH):
        batch = pending[start:start + EMBED_BATCH]
        index.embed([turn for turn, _ in batch], model.encode([text for _, text in batch]))


def _index_identity(handle):
    """(key, stamp) of a session in the search index; the stamp changes whenever its content may have."""
    if handle.archive:
        return f"archive:{handle.archive['key']}", handle.archive["revision"]
    if handle.path is not None:
        stat = handle.path.stat()
        return f"{handle.source}:{handle.path}", f"{stat.st_mtime_ns}:{stat.st_size}"
    return f"{handle.source}:{handle.composer_id or handle.uuid}", repr(handle.mtime)


def _search_index():
    from one_conv.ranking import SearchIndex
    return SearchIndex(Path(os.environ.get("ONE_CONV_SEARCH_INDEX", str(STATE_DIR / SEARCH_INDEX))))


def _indexed_scope(index, sessions, candidates, complete_sources, keep_indexed_archive):
    """Sessions in scope keyed by index key, after re-indexing those that changed.

    Archived sessions are indexed only once the hub lists them as candidates, so a search never
    downloads the whole archive; `keep_indexed_archive` also keeps archived sessions already indexed.
    `complete_sources`, when `sessions` lists every session of those sources, drops their indexed
    sessions that no longer exist.
    """
    stamps = index.stamps()
    scope, present = {}, set()
    for h in sessions:
        try:
            key, stamp = _index_identity(h)
        except OSError:  # Deleted since it was listed.
            continue
        present.add(key)
        if h.archive and h.archive["key"] not in candidates and not (keep_indexed_archive and stamps.get(key) == stamp):
            continue
        if stamps.get(key) != stamp:
            try:
                turns = _handle_iter_turns(h, include_subagents=False)
            except click.ClickException as error:  # One unreadable archived conversation must not hide the rest.
                log.warning("%s: %s", h.uuid, error.message)
                continue
            index.replace(key, h.source, stamp, ((turn.ts, turn.role, rendered) for turn in turns
                                       if (rendered := _render_turn(turn, raw=False))))
        scope[key] = h
    if complete_sources:
        index.forget(complete_sources, present)
    return scope


def _ranked_search(needles, sessions, candidates, limit, complete_sources, semantic_query=None):
    """Best `limit` turns holding every needle, from the persistent index refreshed for changed sessions.

    With `semantic_query`, turns rank by meaning fused with BM25 over any needle, and already
    indexed archived sessions stay in scope.
    """
    from one_conv.ranking import snippet
    index = _search_index()
    scope = _indexed_scope(index, sessions, candidates, complete_sources, semantic_query is not None)
    if semantic_query is None:
        hits = index.top(needles, scope, limit)
    else:
        model = _semantic_model()
        _embed_pending(index, model, scope)
        hits = index.hybrid(needles, model.encode([semantic_query])[0], scope, limit)
    return [_search_row(scope[key], ts, role, snippet(text, needles)) for key, ts, role, text in hits]


def _archive_candidates(needles, sessions, any_word):
    """Keys of archived conversations holding every needle (any needle with `any_word`), from the hub."""
    archive = _archive_state()
    if not archive or not any(h.archive for h in sessions):
        return set()
    if archive["offline"]:
        log.warning("Archived conversations were not searched.")
        return set()
    from one_conv.archive import ArchiveError
    from concurrent.futures import ThreadPoolExecutor
    try:  # Copies are merged on the full listing; only archived ones holding the needles are read.
        # One hub round trip per needle; in parallel, a several-word query costs about one.
        with ThreadPoolExecutor(len(needles)) as pool:
            listings = list(pool.map(lambda needle: {row["key"] for row in archive["client"].list_conversations(query=needle)},
                                     needles))
    except ArchiveError as error:
        log.warning("%s Archived conversations were not searched.", error)
        return set()
    return set.union(*listings) if any_word else set.intersection(*listings)


@cli.command(epilog="\b\nExamples:\n  one-conv search 'rate limit' --json\n  one-conv search 'bridge reconnect' --ranked --limit 10\n"
                     "  one-conv search 'agent dies when the websocket drops' --semantic")
@click.argument("text")
@_SOURCE_OPTION
@click.option("--project", "project_query", help="Restrict to projects matching this query (default: all).")
@click.option("--limit", default=50, type=click.IntRange(min=1), help="Number of matches to show.")
@click.option("--offline", is_flag=True, help="Search saved history only, without contacting online providers.")
@click.option("--ranked", is_flag=True, help="Match turns holding every word, as a word or word prefix, in any order; best matches first.")
@click.option("--semantic", is_flag=True, help="Rank turns by meaning, fused with matches on any word; best matches first.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def search(text: str, source_filter: str | None, project_query: str | None, limit: int, offline: bool,
           ranked: bool, semantic: bool, as_json: bool) -> None:
    """Full-text search across session transcripts, across every source.

    By default TEXT matches as one exact substring, newest first. --ranked
    matches turns holding every word of TEXT, each as a word or the start of
    one ("build" finds "builds"), and orders them by BM25 relevance.
    --semantic also finds turns that share no word with TEXT: it fuses the
    closeness in meaning of each turn to TEXT, from a small embedding model
    run locally (downloaded once, about 130 MB), with BM25 over turns holding
    any word of TEXT.

    A cheap pre-filter runs before any full parsing — a raw-bytes substring
    check for claude/codex/omp/agy's flat JSONL files, one batched SQL LIKE query
    for cursor's SQLite store (no single-file check is possible there) — so
    searching everywhere stays fast even with a lot of history.

    --ranked reads a full-text index kept in the state directory
    ($ONE_CONV_SEARCH_INDEX overrides its path). Each search re-indexes only
    the sessions that changed since the last one, so the first ranked search
    indexes all history once and later ones parse only what changed. The
    first --semantic search embeds every indexed turn once in the same way.
    """
    from one_conv.ranking import words

    ranked = ranked or semantic
    sources = selected_sources(source_filter, SOURCES)
    needles = words(text) if ranked else [text.lower()]
    if ranked and not needles:
        raise click.BadParameter("The query holds no word to rank.", param_hint="TEXT")
    sessions = _sessions_for_scope(project_query, sources)
    # A semantic hit needs only one word in common with the query, or none.
    candidates = _archive_candidates(needles, sessions, any_word=semantic)
    if ranked:
        results = _ranked_search(needles, sessions, candidates, limit, () if project_query else sources,
                                 text if semantic else None)
    else:
        results = _exact_search(needles[0], sessions, sources, candidates, limit)
    if not offline and (source_filter is None or source_filter == "chatgpt"):
        results.extend(_online_search(text, limit, project_query))
    unique = {(row["source"], row["cwd"], row["session"], row["text"]): row for row in results}
    # Ranked rows keep relevance order; the provider's own hits follow them.
    order = list(unique.values()) if ranked else sorted(unique.values(), key=lambda r: r["ts"], reverse=True)
    results = order[:limit]
    if as_json:
        click.echo(json.dumps(results, ensure_ascii=False))
        return
    for r in results:
        click.echo(f"{_local_ts(r['ts'])}  [{r['source']}]  {r['cwd']}  [{r['session'][:8]}]  {r['role']}: {r['text']}")


# Candidate turns ranked per evidence slot: enough to survive duplicates, caps and the budget.
PACK_DEPTH_PER_EVIDENCE = 6


@cli.command(hidden=True, epilog="\b\nExamples:\n  one-conv local pack 'why did the bridge drop messages'\n"
                                  "  one-conv local pack 'how do we deploy the relay' --max-tokens 2000 --json")
@click.argument("question")
@_SOURCE_OPTION
@click.option("--project", "project_query", help="Restrict to projects matching this query (default: all).")
@click.option("--lexical", is_flag=True, help="Rank by the question's words only, without the embedding model.")
@click.option("--max-tokens", default=4000, show_default=True, type=click.IntRange(min=200),
              help="Token budget of the whole pack (characters / 4).")
@click.option("--max-evidence", default=8, show_default=True, type=click.IntRange(min=1), help="Most excerpts kept.")
@click.option("--max-sessions", default=5, show_default=True, type=click.IntRange(min=1),
              help="Most distinct sessions the excerpts come from.")
@click.option("--max-excerpt-chars", default=600, show_default=True, type=click.IntRange(min=80),
              help="Longest excerpt of one turn.")
@click.option("--fresh-days", default=30, show_default=True, type=click.IntRange(min=1),
              help="Excerpts older than this many days are marked stale.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def pack(question: str, source_filter: str | None, project_query: str | None, lexical: bool, max_tokens: int,
         max_evidence: int, max_sessions: int, max_excerpt_chars: int, fresh_days: int, as_json: bool) -> None:
    """Build an answer pack: cited verbatim excerpts of past turns about QUESTION, within a token budget.

    Hand a pack to another agent instead of making it search and read whole
    conversations. Turns are ranked by closeness in meaning to QUESTION fused
    with BM25 over its subject words, as in `search --semantic`; --lexical
    ranks by the words alone, broadest coverage of them first. Without the
    embedding model (offline first run) the pack falls back to words and warns
    `semantic_unavailable`. Turns are then taken best first while they fit
    --max-tokens, --max-evidence and --max-sessions; a turn repeating one
    already taken is skipped. A matching
    user turn brings the reply that followed it, so a question carries its
    answer. Excerpts are quotes, never summaries: each cites its source,
    project, session (and live address for agent sessions), time and the
    SHA-256 of the whole turn. Secrets (API keys, tokens, private keys,
    password assignments) and the home directory are redacted. Excerpts older
    than --fresh-days are marked stale. Without --json the pack prints as
    Markdown, ready to paste into a prompt.
    """
    from one_conv import pack as packing
    from one_conv.ranking import words

    needles = packing.topic_words(words(question))
    if not needles:
        raise click.BadParameter("The question holds no word to rank.", param_hint="QUESTION")
    limits = packing.Limits(max_tokens, max_evidence, max_sessions, max_excerpt_chars, fresh_days)
    sources = selected_sources(source_filter, SOURCES)
    sessions = _sessions_for_scope(project_query, sources)
    candidates = _archive_candidates(needles, sessions, any_word=True)
    index = _search_index()
    scope = _indexed_scope(index, sessions, candidates, () if project_query else sources, keep_indexed_archive=True)
    vector, fallback = None, []
    if not lexical:
        try:
            model = _semantic_model()
        except (click.ClickException, OSError) as error:  # Words still answer; the pack says it lost meaning ranking.
            log.warning("%s Ranking by words only.", getattr(error, "message", error))
            fallback = ["semantic_unavailable"]
        else:
            _embed_pending(index, model, scope)
            vector = model.encode([question])[0]
    depth = max_evidence * PACK_DEPTH_PER_EVIDENCE

    def offered(row, match):
        turn_id, key, ts, role, text = row
        citation = {name: value for name, value in _search_row(scope[key], ts, role, "").items()
                    if name not in ("ts", "role", "text")}
        return packing.Turn(turn_id, key, ts, role, text, citation, match)

    rows = index.best(needles, vector, scope, depth)
    if vector is None:  # A semantic hit may share no word with the question, so only word ranking is reordered.
        rows = packing.by_coverage(rows, needles)
    ranked = []
    for row in rows:
        ranked.append(offered(row, "query"))
        # A matched question is worth little without its answer, which may share no word with it.
        if row[3] == "user" and (reply := index.following(row[0])) and reply[3] == "assistant":
            ranked.append(offered(reply, "answer"))
    result = packing.build(question, needles, ranked, limits)
    result["ranking"] = "lexical" if vector is None else "semantic"
    result["warnings"] += fallback
    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False))
        return
    click.echo(packing.render(result))


@cli.command(epilog="\b\nExamples:\n  one-conv unread --json\n  one-conv unread --project PROJECT --limit 10")
@_SOURCE_OPTION
@click.option("--project", "project_query", help="Restrict to projects matching this query (default: all).")
@click.option("--limit", default=30, help="Number of threads to show.")
@click.option("--mark-all-read", is_flag=True, help="Don't list anything — just mark everything currently unread as read.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def unread(source_filter: str | None, project_query: str | None, limit: int, mark_all_read: bool, as_json: bool) -> None:
    """List threads with activity you haven't seen yet, across every source.

    Claude Code, Codex, Oh My Pi, agy and the Cursor CLI have no concept of read/unread,
    so those are tracked via local bookkeeping (~/.config/one-conv-cli/read-state.json,
    override with $AGENT_CONV_STATE_DIR): a thread counts as unread until you
    view its full content via `thread` or `read --expand` (or catch up in
    bulk with --mark-all-read), same as a message you've never opened, and
    new activity since the last time makes it unread again. Cursor already
    tracks its own unread state natively — that flag is read directly and
    never written to (--mark-all-read skips Cursor threads; open them in
    Cursor itself to clear it). The very first run will likely show your
    whole Claude/Codex/OMP history as unread — run `unread --mark-all-read` once
    to start clean, then let normal usage keep it current.
    """
    sources = selected_sources(source_filter, SOURCES)
    state = _load_read_state()
    sessions = _sessions_for_scope(project_query, sources)
    unread_handles = [h for h in sessions if _handle_is_unread(h, state)]

    if mark_all_read:
        markable = [h for h in unread_handles if h.source != "cursor"]
        for h in markable:
            _handle_mark_read(h, state)
        _save_read_state(state)
        skipped = len(unread_handles) - len(markable)
        note = f" ({skipped} cursor thread(s) skipped — open them in Cursor to clear its own unread flag)" if skipped else ""
        click.echo(f"Marked {len(markable)} thread(s) as read.{note}")
        return

    unread_handles.sort(key=lambda h: h.mtime, reverse=True)
    results = [_handle_summary(h, state) for h in unread_handles[:limit]]

    if as_json:
        click.echo(json.dumps(results, ensure_ascii=False))
        return
    if not results:
        click.echo("Nothing unread.")
        return
    _print_thread_rows(results, show_cwd=True, show_unread_mark=False, show_source=True)


@cli.command(epilog="\b\nExamples:\n  one-conv find QUERY --json")
@click.argument("text")
@_SOURCE_OPTION
@click.option("--limit", default=30, help="Number of threads to show.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def find(text: str, source_filter: str | None, limit: int, as_json: bool) -> None:
    """Find a thread by name — i.e. by its derived title — across every
    project and source.

    Cursor (IDE and CLI), Oh My Pi and agy store a real thread title; Claude Code/Codex don't,
    so "name" there is the first substantive thing you said in it (same text
    `chats`/`read` derive titles from). Unlike `search`, which matches
    anywhere in a transcript and returns one row per matching turn, this
    matches only the title and returns one row per thread.
    """
    sources = selected_sources(source_filter, SOURCES)
    needle = text.lower()
    needle_bytes = text.encode("utf-8")
    state = _load_read_state()
    results = []
    for h in _sessions_for_scope(None, sources):
        if not h.archive and h.source in ("claude", "codex", "omp"):
            # Cheap prefilter: a title always comes from early in the file,
            # so a raw-byte substring check on the first chunk skips most
            # files without a full parse.
            with _up_to_damage(h.path), rollout.open_transcript(h.path) as f:
                if needle_bytes.lower() not in f.read(8192).lower():
                    continue
        summary = _handle_summary(h, state)
        if needle not in summary["title"].lower():
            continue
        address = _handle_address(h)
        if address:
            summary = {**summary, "address": address}
        results.append(summary)

    results.sort(key=lambda s: s["end"] or s["start"], reverse=True)
    results = results[:limit]
    if as_json:
        click.echo(json.dumps(results, ensure_ascii=False))
        return
    _print_thread_rows(results, show_cwd=True, show_unread_mark=False, show_source=True)


_SKILL_TOOL_USE_NEEDLE = b'"name":"Skill"'


def _parse_iso_ts(ts: str) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


@cli.command("skill-usage", epilog="\b\nExamples:\n  one-conv skill-usage --since-days 30 --json")
@click.option(
    "--since-days",
    default=0,
    help="Only scan sessions modified in the last N days (0 = all history).",
)
@click.option(
    "--recent",
    default=5,
    help="Per skill, how many of its most recent invocations to keep session pointers for (0 = none).",
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def skill_usage(since_days: int, recent: int, as_json: bool) -> None:
    """Tally Skill-tool invocations across every Claude Code session.

    Claude Code records an explicit `Skill` tool_use event (with the invoked
    skill's name in `input.skill`) in the main transcript every time a skill
    is loaded — even when the skill's own work then runs in a background
    subagent, so subagent/sidechain turns don't need to be scanned. This
    walks every project's session files, cheaply pre-filtering each one with
    a raw-bytes substring check before doing any JSON parsing (same trick
    `search`/`find` use) so a full scan of years of history stays fast, and
    reports each distinct skill name invoked: how many times total, and (in
    `--json`) a `recent` list of its last N invocations' `session`/`cwd`/`ts`
    pointers — enough to `one-conv thread <cwd> --session <uuid>` straight
    into the transcript right after a specific load, to actually judge how
    the skill got used (one clean action vs. floundering/back-and-forth),
    not just whether it got used. Text mode only prints the count + most
    recent timestamp; use `--json` for the drill-down pointers.

    Codex and Cursor have no equivalent "Skill" tool concept, so this only
    ever looks at Claude Code history — there is nothing to `--source` this
    command with.

    This command only reports what has been *used*; it has no notion of
    which skills are currently installed, so it never decides what's
    "unused" — that comparison (against the skill directory's own contents)
    is left to the caller.
    """
    cutoff = datetime.now(timezone.utc).timestamp() - since_days * 86400 if since_days > 0 else None

    invocations: dict[str, list[dict]] = {}
    for project_dir in _iter_project_dirs():
        cwd = None
        for path in _session_files(project_dir):
            if cutoff is not None and path.stat().st_mtime < cutoff:
                continue
            with path.open("rb") as f:
                data = f.read()
            if _SKILL_TOOL_USE_NEEDLE not in data:
                continue
            if cwd is None:
                cwd = _project_cwd(project_dir)
            for turn in _iter_turns(path, include_subagents=False):
                turn_epoch = _parse_iso_ts(turn.ts)
                if cutoff is not None and turn_epoch is not None and turn_epoch < cutoff:
                    continue
                for block in turn.blocks:
                    if block.get("type") != "tool_use" or block.get("name") != "Skill":
                        continue
                    name = (block.get("input") or {}).get("skill")
                    if not name:
                        continue
                    invocations.setdefault(name, []).append(
                        {"ts": turn.ts, "session": path.stem, "cwd": cwd}
                    )

    rows = []
    for name, invs in invocations.items():
        invs.sort(key=lambda i: i["ts"], reverse=True)
        rows.append(
            {
                "skill": name,
                "count": len(invs),
                "last_used": invs[0]["ts"],
                "recent": [{"session": i["session"], "cwd": i["cwd"], "ts": i["ts"]} for i in invs[:recent]],
            }
        )
    rows.sort(key=lambda r: r["last_used"], reverse=True)

    if as_json:
        click.echo(json.dumps(rows, ensure_ascii=False))
        return
    if not rows:
        click.echo("No Skill-tool invocations found.")
        return
    for r in rows:
        click.echo(f"{_local_ts(r['last_used'])}  {r['skill']}  ({r['count']}x)")


@cli.command(epilog="\b\nExamples:\n  one-conv fork PROJECT\n  one-conv fork PROJECT --nth 2 --yes")
@click.argument("query")
@click.option("--nth", default=1, help="Which thread to fork, 1 = most recent (default).")
@click.option("--session", "session_uuid", help="Exact session UUID (or prefix) instead of the Nth most recent.")
@click.option("--match", default=0, help="Pick the Nth matching project (1-based).")
@click.option("--yes", is_flag=True, help="Actually launch. Without it, prints the resolved command as a dry-run.")
def fork(query: str, nth: int, session_uuid: str | None, match: int, yes: bool) -> None:
    """Continue a past thread as a NEW thread, leaving the original untouched.

    Resolves a thread the same way `thread` does (project QUERY + --nth /
    --session), then hands off to `claude --resume <uuid> --fork-session` —
    Claude Code's own mechanism for branching a past conversation into a
    fresh session ID instead of mutating the one being resumed. This is the
    one command that actually launches something: it replaces this process
    and takes over the terminal for an interactive `claude` session, from the
    original thread's working directory.

    Defaults to a dry-run that prints what would be launched. Pass --yes to
    actually do it.
    """
    path = _resolve_one_session(query, match, nth, session_uuid)
    cwd = _session_cwd(path) or str(path.parent)
    title = _session_title(path)

    if not yes:
        click.echo("DRY-RUN (nothing launched). Re-run with --yes to fork.")
        click.echo(f"  thread:  {path.stem}  ({title})")
        click.echo(f"  cwd:     {cwd}")
        click.echo(f"  command: claude --resume {path.stem} --fork-session")
        return

    if not Path(cwd).is_dir():
        raise click.ClickException(f"{cwd!r} no longer exists on disk — can't cd there to fork.")
    click.echo(f"Forking thread {path.stem} from {cwd} ...", err=True)
    os.chdir(cwd)
    try:
        os.execvp("claude", ["claude", "--resume", path.stem, "--fork-session"])
    except FileNotFoundError:
        raise click.ClickException("`claude` not found on PATH.")


@cli.command(epilog="\b\nExamples:\n  one-conv send PROJECT 'summarize the open TODOs'\n  one-conv send PROJECT 'run the tests' --fork --yes")
@click.argument("query")
@click.argument("message")
@click.option("--nth", default=1, help="Which thread to continue, 1 = most recent (default).")
@click.option("--session", "session_uuid", help="Exact session UUID (or prefix) instead of the Nth most recent.")
@click.option("--match", default=0, help="Pick the Nth matching project (1-based).")
@click.option("--fork", "fork_session", is_flag=True, help="Continue as a NEW thread instead of appending to the original (like `fork`).")
@click.option("--permission-mode", help="Passed through to claude, e.g. plan / acceptEdits / bypassPermissions / dontAsk.")
@click.option("--timeout", default=300, help="Seconds to wait for a reply before giving up.")
@click.option("--yes", is_flag=True, help="Actually send. Without it, prints the resolved command as a dry-run.")
@click.option("--json", "as_json", is_flag=True, help="Emit Claude's --output-format json reply as-is.")
def send(
    query: str,
    message: str,
    nth: int,
    session_uuid: str | None,
    match: int,
    fork_session: bool,
    permission_mode: str | None,
    timeout: int,
    yes: bool,
    as_json: bool,
) -> None:
    """Send MESSAGE into a thread non-interactively and print Claude's reply.

    Runs `claude --print --resume <uuid> MESSAGE` from the thread's own
    directory — the headless equivalent of resuming it in an interactive
    terminal and typing MESSAGE, without needing a TTY. Without --fork, this
    *is* resuming that exact thread: the reply gets appended to the same
    session file, exactly as if you'd typed it interactively. Pass --fork to
    branch into a new thread instead (like `fork`, but with the message sent
    and the reply captured immediately rather than opening a terminal).

    This is a real write action — the resumed thread may run tools (edit
    files, run commands, ...) depending on its permission mode, which is why
    it defaults to a dry-run. Pass --yes to actually run it. `--permission-mode`
    is passed straight through to `claude`; without it, whatever your global/
    project default is applies, which may prompt or block on anything needing
    approval since there is no interactive terminal to approve it in.
    """
    path = _resolve_one_session(query, match, nth, session_uuid)
    cwd = _session_cwd(path) or str(path.parent)
    title = _session_title(path)
    from one_conv.live import claude as live_claude
    if not fork_session and any(s.id == path.stem for s in live_claude.list_sessions()):
        # A headless resume of an open session writes a second branch into its transcript.
        raise click.ClickException(f"Thread {path.stem} is open in a running Claude Code session. "
                                   f"Use `one-conv live send claude:{path.stem} ...` to message it, or --fork.")

    cmd = ["claude", "--print", "--resume", path.stem]
    if fork_session:
        cmd.append("--fork-session")
    if permission_mode:
        cmd += ["--permission-mode", permission_mode]
    if as_json:
        cmd += ["--output-format", "json"]
    cmd.append(message)

    if not yes:
        click.echo("DRY-RUN (nothing sent). Re-run with --yes to send.")
        click.echo(f"  thread:  {path.stem}  ({title})")
        click.echo(f"  cwd:     {cwd}")
        click.echo(f"  message: {message}")
        click.echo(f"  command: {' '.join(shlex.quote(c) for c in cmd)}")
        return

    if not Path(cwd).is_dir():
        raise click.ClickException(f"{cwd!r} no longer exists on disk.")
    try:
        result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise click.ClickException(f"No reply within {timeout}s (--timeout to extend).")
    except FileNotFoundError:
        raise click.ClickException("`claude` not found on PATH.")
    if result.returncode != 0:
        raise click.ClickException(
            result.stderr.strip() or f"claude exited with status {result.returncode}"
        )
    click.echo(result.stdout if as_json else result.stdout.strip())


def _port_read_hint(handle: SessionHandle, turns: list[dict], low: int, high: int,
                    raw: bool, include_subagents: bool) -> str:
    """How to read turns LOW..HIGH (1-based) of the source thread: a `local thread` command and the MCP equivalent."""
    address = _handle_address(handle)
    target = [address] if address else [handle.project_cwd, "--source", handle.source, "--session", handle.uuid]
    middle = (low + high) // 2
    stamp = turns[middle - 1]["ts"]
    reach = max(middle - low, high - middle)
    window = ["--around", stamp, "--context", str(reach)] if stamp else []
    flags = (["--raw"] if raw else []) + (["--include-subagents"] if include_subagents else [])
    command = shlex.join(["one-conv", "local", "thread", *target, "--no-mark-read", *window, *flags])
    tool = f'query "{address}"' if address else f'query "{handle.project_cwd}", source "{handle.source}", session "{handle.uuid}"'
    if stamp:
        # The MCP tool serves at most 100 turns on each side.
        tool += f', around "{stamp}", context {min(reach, 100)}'
    return f"`{command}` or the one-conv MCP read_conversation tool (namespace \"local\", {tool}{', raw true' if raw else ''})"


def _port_seed_text(handle: SessionHandle, raw: bool, include_subagents: bool, limit: int,
                    budget: int) -> tuple[str, str]:
    """The opening prompt for the new agent, and the sentence naming what it leaves out ('' if nothing)."""
    turns = _handle_rendered_turns(handle, raw, include_subagents, 0)
    plan = handoff.select(turns, budget, limit)
    note = handoff.describe(plan)
    if plan.omitted:
        hints = [(low, high, _port_read_hint(handle, turns, low, high, raw, include_subagents))
                 for low, high in plan.omitted]
        if len(hints) == 1:
            note += f" Read them with {hints[0][2]}."
        else:
            note += " Read them with " + "; ".join(
                f"turns {low}–{high}: {hint}" if low != high else f"turn {low}: {hint}" for low, high, hint in hints) + "."
    title = _handle_title(handle)
    lines = [
        f"Continuing a conversation ported from {handle.source} "
        f"(project: {handle.project_cwd}, thread: {title}, session: {handle.uuid}).",
    ]
    if note:
        lines.append(note)
    lines += ["", "---"]
    for index in plan.kept:
        lines.append(handoff.render_turn(index, turns, plan))
        lines.append("")
    lines += ["---", "", "Please pick up from here."]
    return "\n".join(lines), note


@cli.command(epilog="\b\nExamples:\n  one-conv port PROJECT --into codex\n  one-conv port claude:SESSION --into codex --budget 32000\n  one-conv port PROJECT --into claude --limit 20 --print --yes")
@click.argument("query")
@click.option("--into", "target", type=click.Choice(("claude", "codex")), required=True, help="Which provider to start the new conversation in.")
@_SOURCE_OPTION
@click.option("--session", "session_uuid", help="Port exactly this thread (session UUID or prefix).")
@click.option("--nth", default=1, help="Which thread to port, 1 = most recent (default).")
@click.option("--match", default=0, help="Pick the Nth matching project (1-based).")
@click.option("--limit", default=0, type=click.IntRange(min=0),
              help="Only consider the last N turns besides the first request (0 = as many as --budget allows).")
@click.option("--budget", default=handoff.DEFAULT_BUDGET, show_default=True, type=click.IntRange(min=0),
              help="Characters of transcript in the seed (~4 per token); 0 = the whole thread.")
@click.option("--raw", is_flag=True, help="Include thinking blocks and tool calls/results in the ported transcript.")
@click.option("--include-subagents", is_flag=True, help="Include forked subagent turns (claude source only).")
@click.option("--print", "headless", is_flag=True, help="Send headlessly and print the reply, instead of opening an interactive session.")
@click.option("--permission-mode", help="Passed through to claude in --print mode (plan / acceptEdits / bypassPermissions / dontAsk).")
@click.option("--timeout", default=300, help="Seconds to wait for a reply in --print mode.")
@click.option("--no-mark-read", is_flag=True, help="Don't mark the source thread as read.")
@click.option("--yes", is_flag=True, help="Actually launch/send. Without it, prints what would run as a dry-run.")
def port(
    query: str,
    target: str,
    source_filter: str | None,
    session_uuid: str | None,
    nth: int,
    match: int,
    limit: int,
    budget: int,
    raw: bool,
    include_subagents: bool,
    headless: bool,
    permission_mode: str | None,
    timeout: int,
    no_mark_read: bool,
    yes: bool,
) -> None:
    """Port a thread's content from any source into a BRAND-NEW conversation
    with another provider (--into claude|codex).

    This is not a true resume — each provider only understands its own
    session format, so a Codex or Cursor thread can never literally continue
    inside Claude Code (or vice versa). Instead, the source thread's rendered
    transcript (the same clean text `thread`/`read` show — no raw tool-call
    replay) becomes the *opening prompt* of a fresh session with the target
    provider, started in the same directory, so the model has full context
    to pick up from a similar point without an exact state replay.

    The seed fits --budget characters: a thread that fits transfers whole;
    a longer one keeps its first user request and its most recent turns
    whole, and names the omitted turns with the `local thread` command (and
    MCP call) that reads them. Only a newest turn larger than the budget on
    its own is cut, keeping its end. QUERY may also be a live address,
    NODE/harness:id, as `local thread` accepts.

    Cursor can only ever be a source here, never a --into target: it has no
    CLI at all to start or seed a chat with a prompt (verified — `cursor
    --help` is purely an editor launcher: open files, diff, goto-line; no
    chat/composer flags exist).

    Defaults to a dry-run that prints the resolved source thread and what
    would be launched. Pass --yes to actually do it. Without --print, this
    replaces the current process and hands the terminal off to a real,
    writable interactive session (run it from an actual terminal, not
    scripted) — with --print, it's headless via `claude --print`/`codex exec`,
    capturing and printing just the reply. Since the source thread's full
    content gets rendered either way, marks it read (see `unread`) unless
    --no-mark-read is passed.
    """
    sources = selected_sources(source_filter, SOURCES)
    if LIVE_ADDRESS.fullmatch(query):
        if session_uuid:
            raise click.UsageError("A live address names one conversation; drop --session.")
        handle = _address_handle(query)
    else:
        projects = _resolve_projects(query, match, sources)
        sessions = _all_sessions_for(projects)
        handle = _pick_session_handle(sessions, session_uuid, nth)
    seed, note = _port_seed_text(handle, raw, include_subagents, limit, budget)
    cwd = handle.project_cwd
    title = _handle_title(handle)

    if target == "claude":
        cmd = ["claude"]
        if headless:
            cmd.append("--print")
            if permission_mode:
                cmd += ["--permission-mode", permission_mode]
        cmd.append(seed)
    else:
        cmd = ["codex", "exec", seed] if headless else ["codex", seed]

    if not yes:
        click.echo("DRY-RUN (nothing launched). Re-run with --yes to port.")
        click.echo(f"  from:    [{handle.source}] {handle.uuid}  ({title})")
        click.echo(f"  into:    {target} ({'headless' if headless else 'interactive'})")
        click.echo(f"  cwd:     {cwd}")
        first_line = seed.splitlines()[0] if seed else ""
        click.echo(f"  seed:    {len(seed)} chars, {len(seed.splitlines())} lines — {first_line}")
        click.echo(f"  context: {note or 'whole thread, nothing omitted'}")
        cmd_display = cmd[:-1] + [f"<seed: {len(seed)} chars>"]
        click.echo(f"  command: {' '.join(shlex.quote(c) for c in cmd_display)}")
        return

    if not Path(cwd).is_dir():
        raise click.ClickException(f"{cwd!r} no longer exists on disk.")

    if not no_mark_read:
        state = _load_read_state()
        _handle_mark_read(handle, state)
        _save_read_state(state)

    if headless:
        try:
            result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise click.ClickException(f"No reply within {timeout}s (--timeout to extend).")
        except FileNotFoundError:
            raise click.ClickException(f"`{cmd[0]}` not found on PATH.")
        if result.returncode != 0:
            raise click.ClickException(
                result.stderr.strip() or f"{cmd[0]} exited with status {result.returncode}"
            )
        click.echo(result.stdout.strip())
        return

    click.echo(f"Porting [{handle.source}] {handle.uuid} into {target} at {cwd} ...", err=True)
    os.chdir(cwd)
    try:
        os.execvp(cmd[0], cmd)
    except FileNotFoundError:
        raise click.ClickException(f"`{cmd[0]}` not found on PATH.")



@cli.group("chatgpt", epilog="\b\nExamples:\n  one-conv chatgpt accounts\n  one-conv chatgpt search 'assurance' --limit 10")
def chatgpt_group() -> None:
    """Sync and inspect chatgpt.com web chats (the only source with no local store)."""


@chatgpt_group.command("accounts", epilog="\b\nExamples:\n  one-conv chatgpt accounts\n  one-conv chatgpt accounts --json")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def chatgpt_accounts(as_json: bool) -> None:
    """Show cached accounts, and which ones a browser profile can refresh."""
    cached = {a.get("account_id"): a for a in _chatgpt_cached_accounts()}
    live = {}
    for auth in _chatgpt_accounts():
        live[auth["account_id"]] = auth
    rows = []
    for account_id in dict.fromkeys(list(live) + list(cached)):
        meta = cached.get(account_id, {})
        auth = live.get(account_id)
        rows.append({
            "account_id": account_id,
            "email": (auth or meta).get("email", ""),
            "plan": (auth or meta).get("plan", ""),
            "structure": (auth or meta).get("structure", ""),
            "signed_in_profile": auth["profile"] if auth else None,
            "cached_conversations": len(_chatgpt_conv_files(account_id)),
            "last_synced": meta.get("synced"),
        })
    if as_json:
        click.echo(json.dumps(rows, ensure_ascii=False))
        return
    if not rows:
        click.echo("No ChatGPT account found: sign in to chatgpt.com in Chrome/Arc/Brave/Edge, then `one-conv chatgpt sync`.")
        return
    for r in rows:
        where = f"signed in via {r['signed_in_profile']}" if r["signed_in_profile"] else "cached only (signed out)"
        click.echo(f"{r['email'] or r['account_id']}  [{r['plan']}/{r['structure']}]  "
                   f"{r['cached_conversations']} cached  — {where}")


def _chatgpt_sync_round(limit: int, refresh: bool, assets: bool,
                        account_filter: str | None, verbose: bool) -> list[dict]:
    """One pass over every signed-in account. Re-authenticates as it goes, so
    a long `--until-complete` run survives a token going stale between rounds."""
    results = []
    for auth in _chatgpt_accounts():
        if account_filter and account_filter not in (auth["account_id"], auth["email"]):
            continue

        def progress(done: int, total: int, title: str, _email=auth["email"]) -> None:
            click.echo(f"  [{done}/{total}] {_email}: {title[:60]}", err=True)

        stats = _chatgpt_sync_account(
            auth, limit=limit, refresh=refresh, assets=assets,
            progress=progress if verbose else None,
        )
        stats.update(account_id=auth["account_id"], email=auth["email"], profile=auth["profile"])
        results.append(stats)
        if verbose:
            line = (f"{auth['email']}: {stats['listed']} listed, "
                    f"{stats['fetched']} fetched, {stats['skipped']} unchanged")
            if assets:
                line += f", {stats['assets']} files saved"
                if stats["assets_missing"]:
                    line += f", {stats['assets_missing']} gone from chatgpt.com"
                if stats["assets_blocked"]:
                    line += f", {stats['assets_blocked']} rate-limited"
            click.echo(line)
    return results


def _chatgpt_outstanding(results: list[dict]) -> int:
    """Work a later round could still pick up. Files already gone from
    chatgpt.com are excluded — waiting will never bring those back."""
    return sum(r["remaining"] + r["assets_blocked"] for r in results)


def _chatgpt_sync_targeted(conversation_ids: tuple[str, ...], search_text: str | None,
                           limit: int, assets: bool, account_filter: str | None,
                           as_json: bool) -> None:
    """Sync a named handful rather than the whole account.

    The id `chatgpt search` returns is the one the conversation endpoint
    takes, so anything findable is directly fetchable — no listing, no rounds.
    """
    results = []
    for auth in _chatgpt_accounts():
        if account_filter and account_filter not in (auth["account_id"], auth["email"]):
            continue
        account_dir = _chatgpt_account_dir(auth["account_id"])
        _chatgpt_write_account(account_dir, auth)
        cached = {f.stem for f in _chatgpt_conv_files(auth["account_id"])}
        wanted: list[tuple[str, str | None]] = [(c, None) for c in conversation_ids]
        if search_text:
            wanted += [(h["conversation_id"], h.get("title"))
                       for h in _chatgpt_remote_search(auth["session"], search_text, limit)
                       if h.get("conversation_id") not in cached]
        for cid, title in wanted:
            outcome, doc = _chatgpt_fetch_conversation(auth["session"], cid)
            files = 0
            if outcome == "ok":
                _chatgpt_store_conversation(account_dir, cid, doc, title)
                title = title or doc.get("title") or ""
                if assets:
                    files, _gone, _blocked = _chatgpt_download_doc_assets(
                        auth["session"], account_dir, doc)
            results.append({"account": auth["email"], "id": cid,
                            "title": title or "", "outcome": outcome, "assets": files})
            if not as_json:
                mark = {"ok": "synced", "missing": "gone from chatgpt.com",
                        "quota": "rate-limited, retry later"}[outcome]
                extra = f" (+{files} files)" if files else ""
                click.echo(f"  {cid[:8]}  {(title or '')[:44]:46} {mark}{extra}")
    if as_json:
        click.echo(json.dumps(results, ensure_ascii=False))
        return
    if not results:
        click.echo("Nothing to do — every match is already cached.")
        return
    ok = sum(1 for r in results if r["outcome"] == "ok")
    click.echo(f"{ok}/{len(results)} synced into the cache.")


@chatgpt_group.command("sync", epilog="\b\nExamples:\n  one-conv chatgpt sync --search 'assurance'\n  one-conv chatgpt sync 690326c8-...")
@click.argument("conversation_ids", nargs=-1)
@click.option("--search", "search_text", default=None,
              help="Sync only what this chatgpt.com search finds (and the cache lacks).")
@click.option("--limit", default=1000, help="Most recent conversations to consider per account.")
@click.option("--refresh", is_flag=True, help="Refetch bodies even when the cached copy is current.")
@click.option("--assets", is_flag=True,
              help="Also download attached images/PDFs/audio (slower: each file costs extra requests).")
@click.option("--until-complete", is_flag=True,
              help="Keep going in rounds, waiting for the quota to refill, until nothing is left.")
@click.option("--wait", default=900, show_default=True,
              help="Seconds to wait between rounds of --until-complete.")
@click.option("--max-rounds", default=60, show_default=True,
              help="Safety stop for --until-complete.")
@click.option("--account", "account_filter", default=None, help="Only this account id or email.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def chatgpt_sync(conversation_ids: tuple[str, ...], search_text: str | None, limit: int,
                 refresh: bool, assets: bool, until_complete: bool, wait: int,
                 max_rounds: int, account_filter: str | None, as_json: bool) -> None:
    """Copy chatgpt.com conversations into the local cache, per signed-in account.

    Scope it by argument — the work is the same, only the selection differs:

    \b
      chatgpt sync                        every conversation (bulk backfill)
      chatgpt sync --search "assurance"   only what that search finds
      chatgpt sync 690326c8-...           only these conversation ids

    Targeted forms answer in seconds and are the normal way to read something
    `chatgpt search` turned up. The bulk form exists to populate the offline,
    cross-source `one-conv search`/`read`; chatgpt.com meters reads by quota
    rather than by pace, so it stops early on a large history and
    `--until-complete` re-runs it on a timer. It is safe to interrupt — the
    cache is the progress.

    Reads the session straight out of a local Chromium profile, so there is
    nothing to log into here.
    """
    verbose = not as_json
    if conversation_ids or search_text:
        _chatgpt_sync_targeted(conversation_ids, search_text, limit, assets,
                               account_filter, as_json)
        return
    rounds: list[list[dict]] = []
    for round_no in range(1, (max_rounds if until_complete else 1) + 1):
        if until_complete and verbose:
            click.echo(f"— round {round_no} —", err=True)
        results = _chatgpt_sync_round(limit, refresh, assets, account_filter, verbose)
        if not results:
            if rounds:
                break  # accounts vanished mid-run (signed out); keep what we have
            raise click.ClickException(
                "No signed-in ChatGPT session found in any local browser profile. "
                "Sign in to chatgpt.com in Chrome/Arc/Brave/Edge and retry."
            )
        rounds.append(results)
        outstanding = _chatgpt_outstanding(results)
        if not until_complete:
            break
        if not outstanding:
            if verbose:
                click.echo("nothing outstanding — sync complete.")
            break
        if round_no < max_rounds:
            if verbose:
                click.echo(f"  {outstanding} outstanding; waiting {wait}s for the quota to refill…", err=True)
            time.sleep(wait)

    totals = {k: sum(r.get(k, 0) for rd in rounds for r in rd)
              for k in ("fetched", "skipped", "assets", "assets_missing")}
    if as_json:
        click.echo(json.dumps({"rounds": rounds, "totals": totals}, ensure_ascii=False))
        return
    if until_complete:
        click.echo(f"{len(rounds)} round(s): {totals['fetched']} conversations fetched, "
                   f"{totals['assets']} files saved, {totals['assets_missing']} gone from chatgpt.com")
        left = _chatgpt_outstanding(rounds[-1]) if rounds else 0
        if left:
            click.echo(f"{left} still outstanding — re-run to continue.", err=True)
    else:
        for r in rounds[0]:
            if r["remaining"]:
                click.echo(
                    f"  {r['remaining']} not fetched — chatgpt.com's quota is spent. "
                    f"Re-run (or use --until-complete); cached conversations are skipped, "
                    f"so it resumes where this stopped.",
                    err=True,
                )


@chatgpt_group.command("search", epilog="\b\nExamples:\n  one-conv chatgpt search 'assurance' --limit 10\n  one-conv chatgpt search 'assurance' --account EMAIL --json")
@click.argument("text")
@click.option("--limit", default=30, show_default=True, help="Maximum hits per account.")
@click.option("--account", "account_filter", default=None, help="Only this account id or email.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
def chatgpt_search(text: str, limit: int, account_filter: str | None, as_json: bool) -> None:
    """Search chatgpt.com's own index, live — no sync needed.

    Unlike `one-conv search`, which reads the local cache across every
    source, this asks chatgpt.com to match across the account's whole history,
    so it finds conversations that have never been pulled locally. Rows for
    those are marked, and `chatgpt sync` is what brings their text down.
    """
    rows = []
    for auth in _chatgpt_accounts():
        if account_filter and account_filter not in (auth["account_id"], auth["email"]):
            continue
        cached = {p.stem for p in _chatgpt_conv_files(auth["account_id"])}
        for hit in _chatgpt_remote_search(auth["session"], text, limit):
            cid = hit.get("conversation_id") or ""
            snippet = _chatgpt_clean(((hit.get("payload") or {}).get("snippet") or "")).replace("\n", " ")
            rows.append({
                "source": "chatgpt",
                "cwd": f"chatgpt:{auth['email']}",
                "uuid": cid,
                "title": hit.get("title") or "",
                "ts": datetime.fromtimestamp(
                    _chatgpt_epoch(hit.get("update_time")), tz=timezone.utc
                ).isoformat() if hit.get("update_time") else "",
                "snippet": snippet,
                "cached": cid in cached,
            })
    # The server pages by relevance, so concatenated pages arrive unordered;
    # every other command here lists most recently active first.
    rows.sort(key=lambda r: r["ts"], reverse=True)
    if as_json:
        click.echo(json.dumps(rows, ensure_ascii=False))
        return
    if not rows:
        click.echo(f"No chatgpt.com conversation matches {text!r}.")
        return
    for r in rows:
        mark = "" if r["cached"] else "  (not synced)"
        click.echo(f"{_local_ts(r['ts'])}  [chatgpt]  {r['cwd']}  [{r['uuid'][:8]}]  "
                   f"{r['title'][:44]}{mark}")
        if r["snippet"]:
            click.echo(f"    {r['snippet'][:160]}")
    missing = sum(1 for r in rows if not r["cached"])
    if missing:
        click.echo(f"\n{missing} of {len(rows)} hit(s) are not in the local cache yet — "
                   f"`one-conv chatgpt sync` pulls their text down.", err=True)


@cli.command("cloud", context_settings={"ignore_unknown_options": True, "allow_extra_args": True}, add_help_option=False,
             epilog="\b\nExamples:\n  one-conv cloud providers\n  one-conv cloud sync chatgpt --limit 10")
@click.pass_context
def cloud_command(context):
    """Inspect and sync experimental session-based cloud adapters."""
    from one_conv.cloud_cli import cloud_group
    cloud_group.main(args=context.args, prog_name=context.command_path, standalone_mode=False,
                    obj={"browser_accounts": _chatgpt_accounts})


_FEED_SOURCES = ("claude", "codex", "cursor", "cursor-cli", "omp", "agy")


def _feed_stamp(handle: SessionHandle) -> str:
    """size:mtime_ns:inode of a file transcript; empty for SQLite stores, which are always parsed.

    A cursor-agent store.db can gain turns in its -wal file while store.db itself is untouched.
    """
    if handle.path is None or handle.source in ("cursor", "cursor-cli"):
        return ""
    try:
        stat = handle.path.stat()
    except OSError:
        return ""
    return f"{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ino}"


def _feed_find_threads(addresses: list[str]):
    """Resolve `source:id` addresses (id or unique prefix) to feed threads over local transcripts.

    A `cursor:` address may name an IDE chat or a cursor-agent chat; several matches raise Ambiguous.
    """
    from one_conv.feed import Ambiguous, Thread
    wanted: dict[str, list[tuple[str, str]]] = {}
    for address in addresses:
        source, _, ident = address.partition(":")
        if source in _FEED_SOURCES and ident:
            for candidate in (("cursor", "cursor-cli") if source == "cursor" else (source,)):
                wanted.setdefault(candidate, []).append((address, ident))
    matches: dict[str, list[SessionHandle]] = {address: [] for address in addresses}
    for source, queries in wanted.items():
        for project in _iter_all_projects((source,)):
            for handle in _project_sessions(project):
                for address, ident in queries:
                    if handle.uuid == ident or handle.uuid.startswith(ident):
                        matches[address].append(handle)
    found, missing = {}, []
    for address in addresses:
        handles = matches[address]
        if len(handles) > 1:
            raise Ambiguous(address, [f"{h.source}:{h.uuid}" for h in handles])
        if not handles:
            missing.append(address)
            continue
        handle = handles[0]
        # Live, peers.json and whoami name every Cursor chat `cursor:<id>`, IDE or cursor-agent alike.
        key = f"{'cursor' if handle.source == 'cursor-cli' else handle.source}:{handle.uuid}"
        found[key] = Thread(
            address=key, title=handle.title_hint or Path(handle.project_cwd).name, cwd=handle.project_cwd,
            stamp=_feed_stamp(handle),
            load=lambda h=handle: _handle_iter_turns(h, include_subagents=False),
            visible=lambda turns, h=handle: _handle_drop_noise(h, turns),
            render=lambda turn: _render_turn(turn, raw=False))
    return found, missing


def _feed_whoami() -> str | None:
    from one_conv.live import router
    me = router.whoami()
    return me.address if me and not me.id.startswith("?") else None


def _feed_root() -> Path:
    from one_conv.live.model import live_home
    return live_home()


def _feed_live_addresses() -> list[str]:
    from one_conv.live import router
    return [session.address for session in router.list_all()]


def _feed_inbox_path(reader: str) -> Path | None:
    from one_conv.live import router
    try:
        return router.fyi_inbox(reader)
    except router.LiveError:  # a reader address that cannot name an inbox file has no FYI messages
        return None


def _feed_board_lines(reader: str) -> list[str]:
    from one_conv import board
    return board.unread_lines(reader)


from one_conv.feed import build_feed_command  # noqa: E402

_feed_command = build_feed_command(_feed_find_threads, _feed_whoami, _feed_root, _feed_live_addresses,
                                   _feed_inbox_path, _feed_board_lines)
_feed_command.hidden = True
cli.add_command(_feed_command)

install_namespaces(cli, lambda: _chatgpt_accounts(), lambda: _claude_accounts(), LOGIN_PROFILES_DIR)
# live send and the send_message tool reach claude-chat: addresses through these logins.
_register_cloud_accounts(lambda: _claude_accounts())


from one_conv.live.cli import build_live_group  # noqa: E402


def _teleport_transcript(address: str) -> dict:
    """What `live teleport` reads from a session here: its tool calls, transcript file, handoff seed and last request."""
    handle = _address_handle(address)
    turns = _handle_iter_turns(handle, include_subagents=False)
    blocks = [block for turn in turns for block in turn.blocks if block.get("type") == "tool_use"]
    seed, _ = _port_seed_text(handle, False, False, 0, handoff.DEFAULT_BUDGET)
    requests = [turn["text"] for turn in _handle_rendered_turns(handle, False, False, 0) if turn["role"] == "user"]
    # The newest request is often the ask to teleport itself; the task is the one before it.
    task = next((text for text in reversed(requests) if "teleport" not in text.lower()), requests[-1] if requests else "")
    return {"blocks": blocks, "path": str(handle.path) if handle.path else None, "cwd": handle.project_cwd,
            "seed": seed, "summary": " ".join(task.split())[:200]}


def _swarm_turns(address: str) -> list[Turn] | None:
    """A cursor or agy session's turns for `live swarm-view`, found by id without listing every project."""
    from one_conv.live.model import is_session_id
    harness, _, session = address.partition(":")
    if not is_session_id(session):
        return None
    if harness == "agy":
        path = _agy_transcript(AGY_BRAIN_DIR / session)
        return list(_agy_iter_turns(path)) if path else None
    if harness != "cursor":
        return None
    store = next(CURSOR_CLI_CHATS_DIR.glob(f"*/{session}/store.db"), None)
    return (_cursor_cli_iter_turns(store) if store else _cursor_iter_turns(session)) or None


# Hooks and extensions call back into this checkout through uv, whose script environment
# survives dependency changes; the running interpreter's cached environment may not.
_UV = shutil.which("uv")
_live_group = build_live_group([_UV, "run", "--quiet", "--script", str(Path(__file__).resolve())] if _UV
                               else [sys.executable, "-O", str(Path(__file__).resolve())], _teleport_transcript,
                               _swarm_turns)
# Names agents guess for existing commands.
_live_group.add_command(hidden_alias(_live_group.commands["ls"], "list"))
_live_group.add_command(hidden_alias(cli.commands["local"].commands["thread"], "read", LOCAL_SOURCES))
cli.add_command(_live_group)


from one_conv.board_cli import build_board_group  # noqa: E402

cli.add_command(build_board_group())


@cli.command("mcp", epilog="\b\nExamples:\n  one-conv mcp\n  one-conv mcp --config")
@click.option("--config", is_flag=True, help="Print MCP client JSON with resolved paths, then exit.")
def mcp_command(config):
    """Serve conversation readers over local MCP stdio.
    """
    from one_conv.mcp_server import create_server
    if config:
        click.echo(json.dumps({"mcpServers": {"one-conv": {
            "command": sys.executable, "args": ["-O", str(Path(__file__).resolve()), "mcp"],
        }}}, indent=2))
        return
    create_server(update_check.session_notice(STATE_DIR)).run(transport="stdio")


@cli.command("update", epilog="\b\nExamples:\n  one-conv update\n  one-conv update --json\n  one-conv update --yes")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
@click.option("--yes", is_flag=True, help="Pull a git checkout of main. Without it, only reports.")
def update_command(as_json, yes):
    """Check GitHub for a newer one-conv, and pull it with --yes.

    A git checkout compares its HEAD with GitHub's main; the Desktop extension its
    version with the latest release. Other commands print the same notice at most
    once a day; set ONE_CONV_NO_UPDATE_CHECK=1 to silence it. Restart running agents
    after an update so their one-conv MCP server reloads.
    """
    status = update_check.check(STATE_DIR, force=True)
    if as_json:
        click.echo(json.dumps({**asdict(status), "outdated": status.outdated}))
    elif status.kind == "copy":
        click.echo(f"one-conv at {update_check.ROOT} is neither a git checkout nor the Desktop extension: "
                   f"its version is unknown. Reinstall from https://github.com/{update_check.REPO} to get updates.")
    elif not status.outdated:
        click.echo(f"one-conv is up to date ({status.kind} {status.local[:12]}).")
    else:
        click.echo(update_check.notice(status).rsplit(" Tell the user", 1)[0])
    if not yes or not status.outdated:
        return
    if status.kind != "git":
        raise click.ClickException(f"Only a git checkout updates itself: {update_check.how_to_update(status)}")
    try:
        click.echo(update_check.pull())
    except ValueError as error:
        raise click.ClickException(str(error)) from None
    click.echo("Updated. Restart running agents to reload the one-conv MCP server.")


if __name__ == "__main__":
    cli()
