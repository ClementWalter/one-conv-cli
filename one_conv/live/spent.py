"""Whether an agent on this machine stopped because its subscription ran out of credit.

Claude Code, Codex and omp write the refusal in the transcript, as data: that is read first, since a
screen only shows wording, which an agent that discusses limits shows as well. Cursor and agy
keep no such record, so their interface is read, at the bottom of the screen and while no turn runs.
"""

import json
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .. import rollout
from . import claude, codex, omp, spawn
from .model import is_session_id, parse_address

# The refusal can be followed by megabytes of saved requests and attachments that no turn answered.
TAIL_BYTES = 4_000_000
# Limits on some models only; every other one stops the whole subscription.
MODEL_LIMIT = re.compile(r"opus|sonnet|haiku|fable|model|scoped", re.IGNORECASE)
_OMP_LIMIT = re.compile(r"spend limit|usage limit|out of usage|resource_exhausted|RATE_LIMITED_CHANGEABLE|insufficient_quota|"
                        r"credit balance", re.IGNORECASE)
SCREENS = {"cursor": re.compile(r"you.re out of usage|hit your (?:\w+ ){0,3}limit|usage limit reached", re.IGNORECASE),
           "agy": re.compile(r"quota (?:limit )?reached|RESOURCE_EXHAUSTED", re.IGNORECASE)}


@dataclass(frozen=True)
class Spent:
    """The refusal an agent sits on; `until` is when its limit starts over, 0 when the harness did not say."""

    until: float = 0.0
    # The limit is the model's alone: the same subscription still runs other models.
    model_only: bool = False


_paths: dict[str, Path] = {}


def transcript(address: str) -> Path | None:
    """The transcript file of a claude, codex or omp session of this machine."""
    if (known := _paths.get(address)) and known.exists():
        return known
    harness, session = parse_address(address)
    if harness is None or not is_session_id(session):
        return None
    if harness == "claude":
        found = claude.stored_transcript(session)
    elif harness in ("codex", "omp"):
        folder = codex.codex_home() / "sessions" if harness == "codex" else omp.omp_home() / "agent" / "sessions"
        found = max(rollout.find(folder, f"*{session}"), key=lambda path: path.stat().st_mtime, default=None)
    else:
        return None
    if found:
        _paths[address] = found
    return found


def event_of(line: bytes) -> dict | None:
    """One transcript line; None for one that is cut, half written or no event."""
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def _backwards(path: Path, marker: bytes) -> Iterator[dict]:
    """The transcript's events that hold `marker`, newest first."""
    with rollout.open_transcript(path) as handle:
        handle.seek(max(0, handle.seek(0, os.SEEK_END) - TAIL_BYTES))
        lines = handle.read().splitlines()
    for line in reversed(lines):
        if marker in line and (event := event_of(line)):
            yield event


def _claude(path: Path) -> Spent | None:
    for event in _backwards(path, b'"assistant"'):
        if event.get("type") != "assistant" or event.get("isSidechain"):
            continue
        limits = event.get("quotaLimits") or {}
        if event.get("error") != "rate_limit" or limits.get("status") != "rejected":
            return None
        return Spent(float(limits.get("resetsAt") or 0), bool(MODEL_LIMIT.search(str(limits.get("rateLimitType") or ""))))
    return None


def _codex(path: Path) -> Spent | None:
    for event in _backwards(path, b'"task_'):
        payload = event.get("payload") or {}
        if payload.get("type") == "task_started":
            return None
        if payload.get("type") == "task_complete":
            return Spent() if (payload.get("error") or {}).get("codex_error_info") == "usage_limit_exceeded" else None
    return None


def _omp(path: Path) -> Spent | None:
    for event in _backwards(path, b'"assistant"'):
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        if message.get("role") != "assistant":
            continue
        return Spent() if message.get("stopReason") == "error" and _OMP_LIMIT.search(str(message.get("errorMessage"))) else None
    return None


READERS: dict[str, Callable[[Path], Spent | None]] = {"claude": _claude, "codex": _codex, "omp": _omp}


def of(harness: str, address: str, screen: str) -> Spent | None:
    """What keeps the agent whose screen is `screen` from taking a turn, when that is its credit."""
    if spawn.turn_runs(screen):
        return None
    if harness in SCREENS:
        return Spent() if spawn.notice(SCREENS[harness], screen) else None
    path = transcript(address) if address else None
    try:
        return READERS[harness](path) if path and harness in READERS else None
    except OSError:
        return None
