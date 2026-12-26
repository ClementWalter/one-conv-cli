"""What is left of each harness's subscription on this machine, and which one another agent can fall back on.

Every reading comes from the harness itself and costs no token: Claude Code's `/usage`, whose answer
it also keeps in its config file; Codex's app-server; `agy -p /usage`; `omp usage`. Cursor tells
only whether somebody is logged in. What an agent met counts as well: `observe` records that a
harness refused a turn for lack of credit, which is all there is to know where no reading exists.

Two harnesses can draw on one account (omp logged in to ChatGPT does what Codex does). An account shows
as a short digest of its id, the same on every machine, so shared ones can be told apart from spare ones.
"""

import hashlib
import json
import logging
import os
import re
import select
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime
from pathlib import Path

from . import harnesses, omp, spawn
from .model import live_home

logger = logging.getLogger(__name__)

# OUT and SIGNED_OUT cannot take a turn; UNKNOWN may: nothing says otherwise.
OK, LOW, OUT, SIGNED_OUT, UNKNOWN = "ok", "low", "out", "signed out", "unknown"
USABLE = (OK, LOW, UNKNOWN)
# Percent of a limit from which a subscription is about to run out.
LOW_PERCENT = 90.0
# A reading this recent is good enough: a fresh one starts the harness, seconds of CPU.
FRESH_SECONDS = 600.0
# An older one says nothing any more about a five-hour limit.
STALE_SECONDS = 6 * 3600.0
READ_SECONDS = 60.0
# How long a refusal that named no reset counts.
UNDATED_SECONDS = 1800.0


@dataclass(frozen=True)
class Window:
    """One limit: percent used, when it starts over (0 when unknown), and what it applies to when not to everything."""

    name: str
    used: float
    resets: float = 0.0
    scope: str = ""


@dataclass(frozen=True)
class Sub:
    """One harness's subscription as this machine uses it."""

    harness: str
    state: str = UNKNOWN
    account: str = ""
    plan: str = ""
    windows: tuple[Window, ...] = field(default=())
    # When an OUT one can be used again; 0 when nothing says.
    until: float = 0.0
    note: str = ""
    read: float = 0.0

    @property
    def used(self) -> float | None:
        """The limit closest to its end, in percent; None when no limit is known."""
        return max((window.used for window in self.windows if not window.scope), default=None)

    def for_model(self, model: str) -> "Sub":
        """The same subscription as an agent on `model` meets it: some models have a limit of their own."""
        own = [window for window in self.windows if window.scope and window.scope.lower() in model.lower()]
        return _judged(self, own) if own and self.state in USABLE else self


def from_json(data: dict) -> Sub:
    """A `Sub` another process or another version wrote; fields this one does not know are dropped."""
    known = {item.name for item in fields(Sub)}
    windows = tuple(Window(str(row.get("name") or ""), float(row.get("used") or 0), float(row.get("resets") or 0),
                           str(row.get("scope") or "")) for row in data.get("windows") or [] if isinstance(row, dict))
    return Sub(**{**{key: value for key, value in data.items() if key in known}, "windows": windows})


def digest(account: str) -> str:
    return hashlib.sha256(account.encode()).hexdigest()[:8] if account else ""


def _judged(sub: Sub, windows: Iterable[Window]) -> Sub:
    """`sub` with the state its limits say: it is out until the last of the used-up ones starts over."""
    windows = list(windows)
    spent = [window for window in windows if window.used >= 100]
    if spent:
        return replace(sub, state=OUT, until=0.0 if any(not w.resets for w in spent) else max(w.resets for w in spent))
    return replace(sub, state=LOW if any(window.used >= LOW_PERCENT for window in windows) else OK)


def _epoch(stamp) -> float:
    if isinstance(stamp, (int, float)):
        return float(stamp)
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _number(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _run(argv: list[str]) -> str:
    """Standard output of a harness command, run where it finds no project to load."""
    home = live_home()
    home.mkdir(parents=True, exist_ok=True)
    # Inside an agent these would tell the harness that it is nested in another session.
    env = {key: value for key, value in os.environ.items() if key != "CLAUDECODE"}
    return subprocess.run(argv, cwd=home, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
                          timeout=READ_SECONDS).stdout


# --- Claude Code ----------------------------------------------------------------------------------

CLAUDE_USAGE = ["claude", "-p", "/usage", "--output-format", "json", "--no-session-persistence", "--strict-mcp-config"]
CLAUDE_WINDOWS = {"session": "5 hours", "weekly_all": "week", "weekly_scoped": "week"}


def _claude_config() -> dict:
    try:
        config = json.loads(spawn.claude_config_path().read_text())
    except (OSError, ValueError):
        return {}
    return config if isinstance(config, dict) else {}


def _claude_fetched(config: dict) -> float:
    return _number((config.get("cachedUsageUtilization") or {}).get("fetchedAtMs")) / 1000


def read_claude(max_age: float, run: Callable[[list[str]], str] = _run) -> Sub:
    config = _claude_config()
    if time.time() - _claude_fetched(config) > max_age:
        run(CLAUDE_USAGE)
        config = _claude_config()
    return parse_claude(config, time.time(), bool(spawn.LOGIN_VARIABLES["claude"][0] in os.environ))


def parse_claude(config: dict, now: float, has_token: bool = False) -> Sub:
    login = config.get("oauthAccount") or {}
    account = digest(f"{login.get('accountUuid') or ''}{login.get('organizationUuid') or ''}")
    sub = Sub("claude", account=account, plan=str(login.get("organizationType") or ""), read=now)
    usage, fetched = (config.get("cachedUsageUtilization") or {}).get("utilization") or {}, _claude_fetched(config)
    if not login and not has_token:
        return replace(sub, state=SIGNED_OUT)
    limits = [row for row in usage.get("limits") or [] if isinstance(row, dict)]
    if not limits or now - fetched > STALE_SECONDS:
        return sub
    windows = tuple(Window(CLAUDE_WINDOWS.get(row.get("kind"), str(row.get("kind"))), _number(row.get("percent")),
                           _epoch(row.get("resets_at")),
                           str((((row.get("scope") or {}).get("model")) or {}).get("display_name") or ""))
                    for row in limits)
    # A limit that has started over since the reading is empty again.
    windows = tuple(replace(w, used=0.0, resets=0.0) if 0 < w.resets <= now else w for w in windows)
    judged = _judged(replace(sub, windows=windows, read=fetched), [w for w in windows if not w.scope])
    extra = usage.get("spend") or {}
    if judged.state == OUT and extra.get("enabled") and not extra.get("disabled_reason") and _number(extra.get("percent")) < 100:
        return replace(judged, state=LOW, until=0.0,
                       note=f"plan used up, now on paid extra usage ({_number(extra.get('percent')):.0f}% of its cap)")
    return judged


# --- Codex ----------------------------------------------------------------------------------------


def _codex_limits() -> dict:
    """The answer of a Codex app-server started for this one question."""
    process = subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, cwd=Path.home())
    deadline, buffer = time.monotonic() + READ_SECONDS / 2, b""

    def ask(message: dict) -> None:
        process.stdin.write(json.dumps(message).encode() + b"\n")
        process.stdin.flush()
    try:
        ask({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "one_conv", "version": "1.0"}}})
        while (left := deadline - time.monotonic()) > 0 and select.select([process.stdout], [], [], left)[0]:
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                break
            *lines, buffer = (buffer + chunk).split(b"\n")
            for line in filter(None, lines):
                answer = json.loads(line)
                if answer.get("id") == 1:
                    ask({"method": "initialized"})
                    ask({"id": 2, "method": "account/rateLimits/read"})
                elif answer.get("id") == 2:
                    return answer
    finally:
        process.kill()
        process.communicate()
    return {}


def read_codex(max_age: float, ask: Callable[[], dict] = _codex_limits) -> Sub:
    return parse_codex(ask(), time.time())


def _span(minutes: float) -> str:
    return "week" if minutes == 10080 else f"{minutes / 60:g} hours" if minutes else "limit"


def parse_codex(answer: dict, now: float) -> Sub:
    error, result = answer.get("error"), answer.get("result") or {}
    if isinstance(error, dict) and "authentication" in str(error.get("message")):
        return Sub("codex", SIGNED_OUT, read=now)
    limits = result.get("rateLimits") or {}
    if not limits:
        return Sub("codex", read=now)
    windows = [Window(_span(_number(row.get("windowDurationMins"))), _number(row.get("usedPercent")), _epoch(row.get("resetsAt")))
               for row in (limits.get("primary"), limits.get("secondary")) if isinstance(row, dict)]
    if isinstance(own := limits.get("individualLimit"), dict):
        windows.append(Window("spend cap", 100 - _number(own.get("remainingPercent")), _epoch(own.get("resetsAt"))))
    sub = _judged(Sub("codex", account=digest(str(result.get("accountId") or "")), plan=str(limits.get("planType") or ""),
                      windows=tuple(windows), read=now), windows)
    if sub.state != OUT and (limits.get("rateLimitReachedType") or limits.get("spendControlReached")):
        return replace(sub, state=OUT, until=max((window.resets for window in windows), default=0.0))
    return sub


# --- agy, omp and Cursor --------------------------------------------------------------------------


def _json(text: str) -> dict:
    try:
        data = json.loads(text[text.index("{"):])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def read_agy(max_age: float, run: Callable[[list[str]], str] = _run,
             logged_in: Callable[[str], bool] = harnesses.logged_in) -> Sub:
    if not logged_in("agy"):
        # Without a login `/usage` waits for one instead of saying so.
        return Sub("agy", SIGNED_OUT, read=time.time())
    return parse_agy(_json(run(["agy", "-p", "/usage", "--output-format", "json"])), time.time())


def parse_agy(answer: dict, now: float) -> Sub:
    groups = ((answer.get("command") or {}).get("data") or {}).get("groups") or []
    windows = tuple(Window({"weekly": "week", "5h": "5 hours"}.get(row.get("window"), str(row.get("window"))),
                           100 * (1 - _number(row.get("remaining_fraction"))), _epoch(row.get("reset_time")),
                           # agy's own models are what an agent gets without asking for another.
                           "" if "Gemini" in str(group.get("name")) else str(group.get("name")))
                    for group in groups for row in group.get("buckets") or [] if "remaining_fraction" in row)
    sub = Sub("agy", windows=windows, read=now)
    return _judged(sub, [w for w in windows if not w.scope]) if windows else sub


def omp_provider() -> str:
    """The provider of omp's default model; empty when its config names none."""
    try:
        config = (omp.omp_home() / "agent" / "config.yml").read_text()
    except OSError:
        return ""
    found = re.search(r"^modelRoles:\n(?:[ \t]+.*\n)*?[ \t]+default:[ \t]*([\w.-]+)/", config + "\n", re.MULTILINE)
    return found[1] if found else ""


def read_omp(max_age: float, run: Callable[[list[str]], str] = _run) -> Sub:
    return parse_omp(_json(run(["omp", "usage", "--json"])), omp_provider(), time.time())


def parse_omp(answer: dict, provider: str, now: float) -> Sub:
    """omp logs in to several providers: the default model's one judges it, the others show as limits of their models."""
    windows, account = [], ""
    for report in answer.get("reports") or []:
        name = str(report.get("provider") or "")
        if name == provider:
            account = str((report.get("metadata") or {}).get("accountId") or "")
        for row in report.get("limits") or []:
            windows.append(Window(str(row.get("label") or "limit"), 100 * _number((row.get("amount") or {}).get("usedFraction")),
                                  _number((row.get("window") or {}).get("resetsAt")) / 1000, "" if name == provider else name))
    sub = Sub("omp", account=digest(account), plan=provider, windows=tuple(windows), read=now)
    own = [window for window in windows if not window.scope]
    return _judged(sub, own) if own else sub


def read_cursor(max_age: float, run: Callable[[list[str]], str] = _run) -> Sub:
    about = _json(run(["agent", "about", "--format", "json"]))
    if not about:
        return Sub("cursor", read=time.time())
    return Sub("cursor", UNKNOWN if about.get("userEmail") else SIGNED_OUT, digest(str(about.get("userEmail") or "")),
               str(about.get("subscriptionTier") or ""), read=time.time())


READERS: dict[str, Callable[[float], Sub]] = {"claude": read_claude, "codex": read_codex, "cursor": read_cursor,
                                              "omp": read_omp, "agy": read_agy}


# --- readings kept, and what agents met -----------------------------------------------------------


def _path() -> Path:
    return live_home() / "subscriptions.json"


def _load() -> dict:
    try:
        data = json.loads(_path().read_text())
    except (OSError, ValueError):
        data = {}
    return {"read": data.get("read") or {}, "refused": data.get("refused") or {}}


def _save(change: Callable[[dict], None]) -> None:
    """`change` applied to the file as it is now; several agents read and observe at the same time."""
    with spawn.locked("subscriptions.lock"):
        data = _load()
        change(data)
        tmp = _path().with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(_path())


def observe(harness: str, until: float = 0.0, now: float | None = None) -> None:
    """Record that `harness` refused an agent's turn on this machine for lack of credit."""
    now = now or time.time()
    _save(lambda data: data["refused"].update({harness: {"at": now, "until": until}}))


def _with_refusal(sub: Sub, refused: dict | None, now: float) -> Sub:
    """What an agent met weighs more than a reading that is older, or that cannot tell."""
    if not refused or sub.state in (OUT, SIGNED_OUT):
        return sub
    at, until = _number(refused.get("at")), _number(refused.get("until"))
    if now >= (until or at + UNDATED_SECONDS) or (sub.state != UNKNOWN and sub.read - at > FRESH_SECONDS):
        return sub
    return replace(sub, state=OUT, until=until, note="refused an agent's turn")


def here(max_age: float = FRESH_SECONDS, harnesses: Iterable[str] = spawn.SPAWNABLE, which=shutil.which) -> list[Sub]:
    """The subscription behind each installed harness, read again when the last reading is older than `max_age`."""
    wanted, now, data = [name for name in harnesses if which(spawn.HARNESS_CLI[name])], time.time(), _load()
    kept = {name: from_json(row) for name, row in data["read"].items() if isinstance(row, dict)}

    def one(harness: str) -> Sub:
        known = kept.get(harness)
        if known and now - known.read < max_age:
            return known
        try:
            return READERS[harness](max_age)
        except (OSError, ValueError, AttributeError, TypeError, subprocess.SubprocessError) as error:
            logger.warning("%s: its usage could not be read: %s", harness, error)
            return Sub(harness, read=now)
    with ThreadPoolExecutor(max_workers=max(1, len(wanted))) as pool:
        found = list(pool.map(one, wanted))
    _save(lambda data: data["read"].update({sub.harness: asdict(sub) for sub in found}))
    return [_with_refusal(sub, data["refused"].get(sub.harness), now) for sub in found]


# --- choosing and wording -------------------------------------------------------------------------


def clock(at: float, now: float | None = None) -> str:
    """`16:20` today, `Jan 1 01:00` on another day, in this machine's time."""
    then, today = datetime.fromtimestamp(at), datetime.fromtimestamp(now or time.time())
    return f"{then:%H:%M}" if then.date() == today.date() else f"{then:%b} {then.day} {then:%H:%M}"


def until_words(until: float, now: float | None = None) -> str:
    return f" until {clock(until, now)}" if until else ""


def describe(sub: Sub, now: float | None = None) -> str:
    """`claude: 92% of its 5 hours used, back at 16:20`: one line for an agent that hands out work."""
    if sub.state == OUT:
        return f"{sub.harness}: out of credit{until_words(sub.until, now)}"
    if sub.state == SIGNED_OUT:
        waits = ", or its first start waits for your answers" if sub.harness == "agy" else ""
        return f"{sub.harness}: not logged in{waits}. Run `{harnesses.LOGINS[sub.harness][1]}`"
    if sub.used is None:
        return f"{sub.harness}: nothing says how much is left"
    limits = ", ".join(f"{w.used:.0f}% of its {w.name} used" + (f" (starts over {clock(w.resets, now)})" if w.resets else "")
                       for w in sub.windows if not w.scope)
    return f"{sub.harness}: {limits}" + (f"; {sub.note}" if sub.note else "")
