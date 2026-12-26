"""Installing a coding tool on this machine without a person, and how a person logs it in.

A swarm keeps working when one subscription runs out only if its machine has another tool, logged in.
Every installer is the tool's official one and writes to the user's own folders; the login is the user's.
"""

import shlex
import shutil
import subprocess
from pathlib import Path

from . import spawn

INSTALL_SECONDS = 600
_FETCH = "curl -fsSL --retry 5 --retry-all-errors --retry-delay 2"
# pipefail: a shell succeeds on the empty script a failed download leaves it.
SCRIPTS = {"claude": f"set -o pipefail; {_FETCH} https://claude.ai/install.sh | bash",
           "cursor": f"set -o pipefail; {_FETCH} https://cursor.com/install | bash",
           "omp": f"set -o pipefail; {_FETCH} https://omp.sh/install | sh",
           "agy": f"set -o pipefail; {_FETCH} https://antigravity.google/cli/install.sh | bash"}
PACKAGES = {"claude": "@anthropic-ai/claude-code", "codex": "@openai/codex"}
# agy's first start asks for a colour scheme and shows Google's terms, and takes no brief before a person answers.
_AGY_STARTED = """grep -qs '"onboardingComplete": *true' "${ONE_CONV_AGY_HOME:-$HOME/.gemini/antigravity-cli}/cache/onboarding.json\""""
# Per harness: the check that it is logged in, and the command a person runs to log it in without a browser there.
LOGINS = {"claude": ("claude auth status", "claude auth login"),
          "codex": ("codex login status", "codex login --device-auth"),
          # `agent status` says yes to a login the service refuses; only `about` asks it who is logged in.
          "cursor": ("""[ -n "$CURSOR_API_KEY" ] || agent about --format json | grep -q '"userEmail": *"'""",
                     "NO_OPEN_BROWSER=1 agent login"),
          "agy": (f"agy login --status && {_AGY_STARTED}", "agy login --no-browser && agy"),
          "omp": ("omp usage --json", "omp, then /login")}


class InstallError(RuntimeError):
    """The harness is still missing, and why."""


def installed(harness: str) -> bool:
    return shutil.which(spawn.HARNESS_CLI[harness]) is not None


def install_command(harness: str) -> str:
    """The command that installs `harness` here without a prompt; empty when there is none."""
    if harness in PACKAGES and shutil.which("npm"):
        return f"npm install -g {PACKAGES[harness]}"
    return SCRIPTS.get(harness, "") if shutil.which("curl") else ""


def install(harness: str) -> str:
    """Install `harness` when it is missing; returns the command that did, empty when it was there."""
    if installed(harness):
        return ""
    cli, command = spawn.HARNESS_CLI[harness], install_command(harness)
    if not command:
        raise InstallError(f"`{cli}` is not installed and cannot be installed without a person: "
                           f"{'npm' if harness in PACKAGES else 'curl'} is missing")
    try:
        result = subprocess.run(["/bin/bash", "-c", command], capture_output=True, text=True, timeout=INSTALL_SECONDS, check=False,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as error:
        raise InstallError(f"`{command}` failed: {error}") from None
    if not installed(harness):
        placed = Path.home() / ".local" / "bin" / cli
        if placed.exists():
            raise InstallError(f"{placed} is installed but {placed.parent} is not on PATH")
        raise InstallError(f"`{command}` failed: {(result.stderr or result.stdout).strip()[-500:]}")
    return command


def logged_in(harness: str) -> bool:
    """Whether `harness` can take a brief: a person logged it in and answered what its first start asks."""
    return _succeeds(LOGINS[harness][0])


def _succeeds(check: str) -> bool:
    try:
        return subprocess.run(["/bin/bash", "-c", check], capture_output=True, timeout=60, check=False,
                              stdin=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def login_command(harness: str) -> str:
    """What a person runs to make `harness` ready here; empty when it is."""
    if logged_in(harness):
        return ""
    if harness == "agy" and _succeeds("agy login --status"):
        return "agy"
    return LOGINS[harness][1]


def set_up(harness: str, launcher: list[str]) -> dict:
    """Install `harness` here and connect it to one-conv: what was done, and the login that is left to a person."""
    from . import install as wiring
    command, done = install(harness), []
    if command:
        done.append(f"installed {harness} with `{command}`")
    for step in wiring.plan(launcher):
        if step.harness == harness and step.available() and not step.done():
            step.apply()
            done.append(step.summary)
    return {"harness": harness, "done": done, "login": login_command(harness)}


def script(harness: str) -> str:
    """A shell line for another machine: installs `harness` there when it is missing; a failure is only told."""
    cli = shlex.quote(spawn.HARNESS_CLI[harness])
    return (f"command -v {cli} >/dev/null || ({SCRIPTS[harness]}) >/dev/null "
            f"|| echo {shlex.quote(f'{harness} could not be installed: nothing else depends on it')} >&2")
