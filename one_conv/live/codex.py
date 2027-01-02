"""Codex: a loaded thread holds a flock on `thread-writer-locks/<id>.lock`; `codex queue` delivers into it.

`codex queue` starts a turn on an idle thread, runs after the current turn on a busy
one, and stores the message for the next resume when no process has the thread loaded.

A TUI runs its thread in its own process, out of the daemon's reach, so nothing but its
composer steers a running turn. A message to a TUI in a known tmux pane is therefore
pasted into that composer and submitted, as a person would: a busy agent takes it at
its next tool boundary. Only an empty composer is typed into; an approval or other
prompt would take the Enter as its answer, so those messages go through `codex queue`.
"""

import json
import os
import struct
import subprocess
import sys
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows has no advisory file locks to probe.
    fcntl = None

from .. import rollout
from . import attach, codex_rpc
from .model import LiveSession

# The locks directory also holds bookkeeping files such as `.coordination.lock`.
THREAD_ID = codex_rpc.THREAD_ID
# Codex's background app-server holds every loaded thread, for terminals and the app alike, and keeps it
# after the window on it closed: a thread silent this long is nobody's current conversation.
UNATTENDED_SECONDS = float(os.environ.get("ONE_CONV_CODEX_UNATTENDED_HOURS", "2")) * 3600


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))


def _names() -> dict[str, str]:
    names = {}
    try:
        lines = (codex_home() / "session_index.jsonl").read_text().splitlines()
    except OSError:
        return names
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("id") and row.get("thread_name"):
            names[row["id"]] = row["thread_name"]
    return names


def _cwd(thread_id: str) -> str:
    for path in rollout.find(codex_home() / "sessions", f"rollout-*{thread_id}"):
        try:
            with rollout.open_transcript(path) as handle:
                meta = json.loads(handle.readline())
        except (OSError, ValueError):
            continue
        return meta.get("payload", {}).get("cwd", "")
    return ""


def _last_written(thread_id: str) -> float | None:
    times = []
    for path in rollout.find(codex_home() / "sessions", f"rollout-*{thread_id}"):
        try:
            times.append(path.stat().st_mtime)
        except OSError:
            continue
    return max(times) if times else None


def unattended(thread_id: str, now: float | None = None) -> bool:
    """A thread whose rollout nothing wrote for UNATTENDED_SECONDS; `codex queue` still reaches it."""
    written = _last_written(thread_id)
    return written is not None and (time.time() if now is None else now) - written >= UNATTENDED_SECONDS


def flock_inodes(proc_locks: str) -> set[int]:
    """Inodes under a FLOCK in Linux's /proc/locks (`1: FLOCK ADVISORY WRITE pid maj:min:inode 0 EOF`)."""
    inodes = set()
    for line in proc_locks.splitlines():
        parts = line.split()
        if len(parts) > 5 and parts[1] == "FLOCK":
            try:
                inodes.add(int(parts[5].rsplit(":", 1)[-1]))
            except ValueError:
                continue
    return inodes


def lock_held(path: Path) -> bool:
    """Whether a live Codex holds the flock on a thread lock; a killed one leaves the file unlocked.

    The probe never takes the lock, so a Codex starting up at that instant cannot lose it to us.
    An unknown answer counts as held, which keeps the thread listed.
    """
    try:
        if sys.platform.startswith("linux"):
            # Linux keeps flock and fcntl locks apart, so F_GETLK cannot see Codex's flock.
            return path.stat().st_ino in flock_inodes(Path("/proc/locks").read_text())
        if fcntl is None:
            return True
        fd = os.open(path, os.O_RDONLY)
        try:
            # Darwin's struct flock: l_start, l_len, l_pid, l_type, l_whence; flocks conflict with F_GETLK there.
            request = struct.pack("qqihh", 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
            return struct.unpack("qqihh", fcntl.fcntl(fd, fcntl.F_GETLK, request))[3] != fcntl.F_UNLCK
        finally:
            os.close(fd)
    except OSError:
        return True


def list_sessions() -> list[LiveSession]:
    names = _names()
    sessions = {}
    for lock in sorted((codex_home() / "thread-writer-locks").glob("*.lock")):
        if not THREAD_ID.fullmatch(lock.stem) or not lock_held(lock):
            continue
        sessions[lock.stem] = LiveSession("codex", lock.stem, _cwd(lock.stem), names.get(lock.stem, ""), "loaded",
                                        None, "codex queue")
    # A daemon summary proves runtime activity; unrelated standalone locks remain unverified fallbacks.
    for ident, metadata in codex_rpc.threads(codex_home()).items():
        previous = sessions.get(ident)
        sessions[ident] = LiveSession("codex", ident, metadata["cwd"] or (previous.cwd if previous else _cwd(ident)),
                                     (previous.title if previous else names.get(ident, "")) or metadata["title"],
                                     metadata["status"], None, "codex queue")
    return [sessions[ident] for ident in sorted(sessions) if not unattended(ident)]


def stored_session(thread_id: str) -> LiveSession | None:
    """A thread nobody has loaded still accepts queued messages for its next resume."""
    cwd = _cwd(thread_id)
    if not cwd:
        return None
    return LiveSession("codex", thread_id, cwd, _names().get(thread_id, ""), "not loaded", None, "codex queue")


# The footer Codex shows only under an empty, focused composer; prompts and drafts replace it.
COMPOSER_READY = "? for shortcuts"
# The TUI reads an Enter that follows a paste too closely as a newline in the draft.
PASTE_SETTLE_SECONDS = 0.5


def _tmux(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], input=stdin, check=False, capture_output=True, text=True, timeout=10)


def steer(target: str, text: str, sleep=time.sleep) -> bool:
    """Paste `text` into the Codex composer in tmux pane `target` and submit it; False when the composer is not ready."""
    screen = _tmux("capture-pane", "-p", "-t", target).stdout
    if COMPOSER_READY not in screen:
        return False
    buffer = f"one-conv-{os.getpid()}"
    if _tmux("load-buffer", "-b", buffer, "-", stdin=text).returncode:
        return False
    # -p pastes in brackets, so the message's newlines stay in the draft instead of submitting it.
    if _tmux("paste-buffer", "-p", "-d", "-b", buffer, "-t", target).returncode:
        return False
    sleep(PASTE_SETTLE_SECONDS)
    if _tmux("send-keys", "-t", target, "Enter").returncode:
        raise RuntimeError(f"pasted into tmux pane {target} but could not submit it: press Enter there")
    return True


def deliver(session: LiveSession, text: str) -> str:
    pane = attach.exact_pane(session)
    if pane is not None and steer(pane.target, text):
        return "delivered to its composer"
    result = subprocess.run(["codex", "queue", "--thread", session.id, "--message", text],
                            check=False, capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"codex queue exited {result.returncode}")
    return "delivered" if session.status in ("loaded", "idle", "busy") else "queued until the thread is resumed"
