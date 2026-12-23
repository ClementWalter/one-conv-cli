"""New boxes on demand: rent a Coder workspace, install what agents need, join it to the relay, send it code.

`live box create` goes from nothing to a node `live spawn --on NODE` can use. Every step can be run
again: a box whose setup stopped halfway is finished by creating it once more. Logins stay a person's
job, unless the box gets them as `op://` references (`box.Box.env`).
"""

import re
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from . import box, box_setup, bridge, invite

SETUP_TIMEOUT = 1200.0
JOIN_TIMEOUT = 300.0
SEND_TIMEOUT = 1200.0
# A name both the relay (a node) and Coder (a workspace) accept.
NAME = re.compile(r"[a-z0-9](?:-?[a-z0-9]){0,31}")
# Per harness: the check that it is logged in, how a person logs it in, and the variables that replace a login.
LOGINS = {
    "claude": ("claude auth status", "claude auth login", ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")),
    "codex": ("codex login status", "codex login --device-auth", ()),
}


def rent(name: str, template: str, parameters: tuple[str, ...], run=subprocess.run) -> box.Box:
    """Create Coder workspace `name`; BoxError when one of that name exists already."""
    if not NAME.fullmatch(name) or len(name) > 32:
        raise box.BoxError(f"{name!r} is not a box name: use lowercase letters, digits and single dashes, 32 at most")
    owned = lambda: [server for server in box.workspaces(run) if server.endswith(f"/{name}")]
    if owned():
        raise box.BoxError(f"a Coder workspace named {name} exists already: pick another name, or register it with "
                           f"`one-conv live box add {name} --coder {owned()[0]}`")
    values = [part for parameter in parameters for part in ("--parameter", parameter)]
    box.coder("create", name, "--template", template, "--use-parameter-defaults", *values, "--yes", run=run)
    servers = owned()
    if not servers:
        raise box.BoxError(f"coder created {name} but does not list it")
    return box.Box(node=name, provider="coder", server=servers[0], zone="")


def install(item: box.Box) -> str:
    """Install the base tools as the box's user; returns their versions."""
    box.checked(item, "installing system packages", "sudo -n bash -s", timeout=SETUP_TIMEOUT,
                stdin=box_setup.packages_script() + box_setup.linger_script())
    return box.checked(item, "installing the agents", "bash -s", timeout=SETUP_TIMEOUT,
                       stdin=box_setup.user_script(*box_setup.git_identity()))


def joined(item: box.Box) -> bool:
    """Whether the box's bridge already runs as its node."""
    result = box.run_on(item, "one-conv live serve --status", timeout=60)
    return result.returncode == 0 and re.search(rf"\b{re.escape(item.node)}\b", result.stdout) is not None


def join(item: box.Box, replace: bool = False) -> None:
    """Join the box to this machine's relay as its node, open to teleports."""
    saved = bridge.settings()
    if not (saved.get("hub") and saved.get("token")):
        raise box.BoxError("this machine is not on a relay, so no box can join it: run `one-conv live join` first")
    port = saved.get("hub_port") or invite.DEFAULT_HUB_PORT
    try:
        with invite.reach(saved["hub"], port) as url:
            made = invite.create(url, saved["token"], item.node, invite.parse_ttl(invite.DEFAULT_TTL), replace)
    except (invite.InviteError, ValueError, RuntimeError) as error:
        raise box.BoxError(f"no invite for {item.node}: {error}") from None
    # Over stdin: a command line shows in the box's process list.
    box.checked(item, "joining the relay", timeout=JOIN_TIMEOUT,
                command=f'IFS= read -r code && one-conv live join "$code" --hub-port {int(port)} --accept-teleport --yes',
                stdin=invite.format_invite(saved["hub"], made["node"], made["code"]) + "\n")


def missing_logins(item: box.Box) -> dict[str, str]:
    """Harness -> the command that logs it in, for each installed harness that is not."""
    return {harness: login for harness, (check, login, variables) in LOGINS.items()
            if not any(name in item.env for name in variables)
            and box.run_on(item, f"command -v {harness} >/dev/null && {check} >/dev/null 2>&1").returncode}


def set_up(item: box.Box, replace: bool = False, say: Callable[[str], None] = lambda line: None) -> dict[str, str]:
    """Everything between a running VM and a usable box; returns the logins still missing."""
    box.wake(item)
    say(f"{item.node}: the VM runs; installing tools")
    say(f"{item.node}: {install(item)}")
    if not joined(item):
        join(item, replace)
        say(f"{item.node}: joined the relay")
    box.push_env(item)
    return missing_logins(item)


def _git(cwd: str, *args: str) -> str:
    result = subprocess.run(["git", "-C", cwd, *args], check=False, capture_output=True, text=True, timeout=60)
    return result.stdout.strip() if result.returncode == 0 else ""


def remote_folder(cwd: str) -> str:
    """Where `cwd`'s repository lives on every box, relative to its home; empty outside a git repository."""
    common = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return ""
    # Every worktree of one repository shares one clone on the box.
    root = Path(common).parent if Path(common).name == ".git" else Path(common)
    return f"Documents/{root.name.removesuffix('.git')}"


def uncommitted(cwd: str) -> bool:
    return bool(_git(cwd, "status", "--porcelain"))


def send_checkout(item: box.Box, cwd: str, origin: str) -> str:
    """Put `cwd`'s HEAD on the box and return its folder there.

    A missing clone is made at that commit, with the same remote. An existing one keeps its files: the
    commit only arrives as `refs/remotes/<origin>/<branch>`. Commits travel over ssh, so an unpushed
    branch or a private repository needs no login on the box.
    """
    folder, commit = remote_folder(cwd), _git(cwd, "rev-parse", "HEAD")
    if not folder or not commit:
        raise box.BoxError(f"{cwd} is not a git repository with a commit: give the box's folder with --cwd")
    branch = _git(cwd, "symbolic-ref", "--short", "HEAD") or "detached"
    remote = _git(cwd, "remote", "get-url", "origin")
    quote = box.shlex.quote
    clone = f'"$HOME"/{quote(folder)}'
    has = box.run_on(item, f"git -C {clone} cat-file -e {commit}^{{commit}} 2>/dev/null")
    if has.returncode == box.SSH_FAILED:
        raise box.BoxError(f"{item.node} cannot be reached: {has.stderr.strip()[-300:]}")
    if has.returncode:
        with tempfile.TemporaryFile() as bundle:
            made = subprocess.run(["git", "-C", cwd, "bundle", "create", "-", "HEAD"], check=False, stdout=bundle,
                                  stderr=subprocess.PIPE, text=True, timeout=SEND_TIMEOUT)
            if made.returncode:
                raise box.BoxError(f"git could not bundle {cwd}: {made.stderr.strip()[-300:]}")
            bundle.seek(0)
            tracking = quote(f"refs/remotes/{origin}/{branch}")
            box.checked(item, "receiving the code", timeout=SEND_TIMEOUT, stdin=bundle, command=f"""set -e
file=$(mktemp); trap 'rm -f "$file"' EXIT; cat > "$file"
if [ -d {clone}/.git ]; then git -C {clone} fetch -q "$file" HEAD:{tracking} --force
else
  git init -q {clone}; cd {clone}
  git fetch -q "$file" HEAD:{tracking}
  {f'git remote add origin {quote(remote)}' if remote else ':'}
  git checkout -q -B {quote(branch)} {commit}
fi""")
            if (Path(_git(cwd, "rev-parse", "--show-toplevel")) / ".gitmodules").exists():
                box.checked(item, "fetching submodules", f"cd {clone} && git submodule update -q --init --recursive",
                            timeout=SEND_TIMEOUT)
    return box.checked(item, "finding the code", f"cd {clone} && pwd")
