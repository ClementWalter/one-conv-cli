"""A session that needs no login: it registers like Claude Code and answers `live box check`'s questions.

It writes the same registry file and listens on the same kind of inbox socket as Claude Code, so listing,
delivery, the relay and the archive treat it as any session. It answers one thing, a `one-conv check WORD`
question, with `check-answer WORD`; everything else is only written to its transcript. Answers expect no
reply, so two stubs never relay forever.

`stub_bin/claude` runs it under Claude Code's own name and flags, so `live spawn`'s launch command starts
a stub once its program is that file's full path (tmux looks a bare name up on its server's PATH, not on
the session's). A brief is its first message. It never claims a login: `claude auth status` fails.
"""

import json
import logging
import os
import re
import shutil
import signal
import socket
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import claude, names, router, spawn
from .model import LiveSession

logger = logging.getLogger(__name__)

# An unused stub ends by itself, so a check that was killed leaves nothing running.
LIFETIME_SECONDS = 1800.0
LIFETIME_ENV = "ONE_CONV_STUB_SECONDS"
BINARY = Path(__file__).resolve().parent / "stub_bin" / "claude"
VERSION = "0.0.0 (one-conv stub)"
TITLE = "one-conv check"
QUESTION = re.compile(r"one-conv check ([0-9a-f]{12})\b")
SENDER = re.compile(r'<one-conv-message from="([^"]+)"')


def question(word: str) -> str:
    """The message an agent, or a stub, must answer with `answer(word)`."""
    return (f"one-conv check {word}\nThis is an automatic connection test. Reply to the sender with the one-conv "
            f"send_message tool, expect_reply=false, with exactly this text and nothing else: check-answer {word}")


def answer(word: str) -> str:
    return f"check-answer {word}"


def asked(text: str) -> tuple[str, str] | None:
    """(who to answer, word) of a question in a message or a `live spawn` brief; None for anything else."""
    head = text.split(">", 1)[0]
    message, found = SENDER.match(text), QUESTION.search(text)
    sender = message[1] if message else spawn.started_by(text)
    if not sender or not found or (message and 'reply="none"' in head):
        return None
    return sender, found[1]


class Stub:
    """One registered session: `serve` reads its inbox until it is told to stop or its lifetime ends."""

    def __init__(self, session_id: str, cwd: str, send=router.send):
        # macOS limits a socket path to 104 bytes, more than a project folder may leave.
        self.folder = Path(tempfile.mkdtemp(prefix="oc-stub-"))
        self.session = LiveSession("claude", session_id, cwd, TITLE, "idle", os.getpid(), "socket",
                                   str(self.folder / "s"))
        self.record = claude.claude_home() / "sessions" / f"{os.getpid()}.json"
        self.transcript = claude.transcript(session_id, cwd)
        self.send, self.stopped = send, False
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(self.session.endpoint)
        self.listener.listen(16)
        self.listener.settimeout(0.5)
        self.write("user", "one-conv check session started")
        self.record.parent.mkdir(parents=True, exist_ok=True)
        self.record.write_text(json.dumps({
            "pid": os.getpid(), "sessionId": session_id, "cwd": cwd, "name": TITLE, "status": "idle",
            "kind": "interactive", "entrypoint": "cli", "messagingSocketPath": self.session.endpoint,
            "updatedAt": int(time.time() * 1000)}))

    def write(self, role: str, text: str) -> None:
        """Append one turn to the transcript, in Claude Code's format, so the archive syncs it."""
        self.transcript.parent.mkdir(parents=True, exist_ok=True)
        row = {"type": role, "uuid": uuid.uuid4().hex, "sessionId": self.session.id, "cwd": self.session.cwd,
               "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
               "message": {"role": role, "content": text}}
        with self.transcript.open("a") as handle:
            handle.write(json.dumps(row) + "\n")

    def receive(self, text: str) -> None:
        self.write("user", text)
        found = asked(text)
        if found is None:
            return
        sender, word = found
        try:
            self.send(sender, answer(word), self.session, reply="none")
        except Exception as error:  # A failed answer is evidence for the check; the session must stay to show it.
            logger.exception("could not answer %s", sender)
            self.write("assistant", f"could not answer {sender}: {type(error).__name__}: {error}")
            return
        self.write("assistant", answer(word))

    def serve(self, seconds: float = LIFETIME_SECONDS) -> None:
        deadline = time.monotonic() + seconds
        while not self.stopped and time.monotonic() < deadline:
            try:
                connection, _ = self.listener.accept()
            except TimeoutError:
                continue
            with connection, connection.makefile("r", encoding="utf-8") as lines:
                connection.settimeout(5)
                try:
                    frames = [json.loads(line) for line in lines if line.strip()]
                except (ValueError, OSError) as error:
                    logger.warning("unreadable message: %s", error)
                    continue
            for frame in frames:
                self.receive(str(frame.get("message", {}).get("content", "")))

    def close(self) -> None:
        self.record.unlink(missing_ok=True)
        self.listener.close()
        shutil.rmtree(self.folder, ignore_errors=True)
        names.release(self.session.address)


def lifetime() -> float:
    try:
        return float(os.environ[LIFETIME_ENV])
    except (KeyError, ValueError):
        return LIFETIME_SECONDS


def main(argv: list[str]) -> int:
    """Run as `claude ARGS`: flags are ignored except --session-id, and what follows `--` is the brief."""
    if argv[:1] == ["--version"]:
        sys.stdout.write(VERSION + "\n")
        return 0
    if argv[:1] == ["auth"]:
        sys.stderr.write("the one-conv stub has no login\n")
        return 1
    flags, brief = (argv[:argv.index("--")], " ".join(argv[argv.index("--") + 1:])) if "--" in argv else (argv, "")
    ident = flags[flags.index("--session-id") + 1] if "--session-id" in flags[:-1] else str(uuid.uuid4())
    stub = Stub(ident, os.getcwd())

    def stop(*_) -> None:
        stub.stopped = True
    # tmux sends SIGHUP when its session is killed.
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, stop)
    sys.stdout.write(f"one-conv stub {stub.session.address}\n")
    sys.stdout.flush()
    try:
        if brief:
            stub.receive(brief)
        stub.serve(lifetime())
    finally:
        stub.close()
    return 0
