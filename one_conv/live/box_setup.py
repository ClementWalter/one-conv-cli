"""What a fresh box needs before any agent runs there: the shell scripts that install it.

`live box create` and scripts/box-bootstrap.py run them over ssh. Each is idempotent: running it again
only fills what is missing.
"""

import shlex
import subprocess

from . import harnesses

REPO = "https://github.com/ClementWalter/one-conv-cli"
PACKAGES = "git tmux curl jq ripgrep sqlite3 build-essential unzip python3 ca-certificates gh"
NODE_MAJOR = 22
# First line of ~/.bashrc: Ubuntu's returns early for the non-interactive shells `ssh host cmd` runs,
# and sessions not opened through logind (Coder's agent) get no XDG_RUNTIME_DIR for `systemctl --user`.
# Every tool an agent may call. A box that lacks one is not set up.
TOOLS = ("git", "tmux", "jq", "rg", "gh", "node", "npm", "uv", "claude", "codex", "prek", "one-conv")
# Downloads over a new VM's first minutes of network: a lone failure is retried, a lasting one is an error.
FETCH = "curl -fsSL --retry 5 --retry-all-errors --retry-delay 2"
BASHRC_MARK = "# one-conv box env"
BASHRC_LINE = f'export PATH="$HOME/.local/bin:$PATH" XDG_RUNTIME_DIR="${{XDG_RUNTIME_DIR:-/run/user/$(id -u)}}"  {BASHRC_MARK}'


def packages_script() -> str:
    """As root: the system packages and Node.js every box needs, whoever manages the machine."""
    return f"""set -eo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq {PACKAGES} >/dev/null
if ! command -v node >/dev/null || [ "$(node -p 'process.versions.node.split(".")[0]')" -lt {NODE_MAJOR} ]; then
  {FETCH} https://deb.nodesource.com/setup_{NODE_MAJOR}.x | bash - >/dev/null
  apt-get install -y -qq nodejs >/dev/null
fi
"""


def linger_script() -> str:
    """As root through sudo: lingering for the user who ran sudo, so its bridge runs without a login."""
    return 'loginctl enable-linger "${SUDO_USER:?run through sudo}"\n'


def host_setup_script(user: str, public_key: str) -> str:
    """As root: the Scaleway CLI, the box user and the ssh lockdown; only on a VM this machine owns."""
    return f"""set -e
export DEBIAN_FRONTEND=noninteractive
apt-get install -y -qq ufw fail2ban >/dev/null
command -v scw >/dev/null || curl -fsSL https://raw.githubusercontent.com/scaleway/scaleway-cli/master/scripts/get.sh | sh >/dev/null
id {user} >/dev/null 2>&1 || useradd -m -s /bin/bash {user}
echo '{user} ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/90-{user}
install -d -o {user} -g {user} -m 700 /home/{user}/.ssh
printf '%s\\n' {shlex.quote(public_key)} > /home/{user}/.ssh/authorized_keys
chown {user}:{user} /home/{user}/.ssh/authorized_keys
chmod 600 /home/{user}/.ssh/authorized_keys
loginctl enable-linger {user}
if systemctl list-unit-files scw-fetch-ssh-keys.service >/dev/null 2>&1; then
  systemctl disable --now scw-fetch-ssh-keys.service >/dev/null 2>&1 || true
  systemctl mask scw-fetch-ssh-keys.service >/dev/null
fi
: > /root/.ssh/authorized_keys
rm -f /root/.ssh/instance_keys
printf 'PermitRootLogin no\\nPasswordAuthentication no\\nKbdInteractiveAuthentication no\\n' > /etc/ssh/sshd_config.d/10-box.conf
sshd -t
systemctl reload ssh
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow 22/tcp >/dev/null
ufw --force enable >/dev/null
printf '[sshd]\\nenabled = true\\nbackend = systemd\\nmaxretry = 5\\nbantime = 1h\\n' > /etc/fail2ban/jail.d/sshd.local
systemctl enable fail2ban >/dev/null 2>&1
systemctl restart fail2ban
"""


def root_script(user: str, public_key: str) -> str:
    """As root on a VM this machine owns: packages, then the box user and the ssh lockdown."""
    return packages_script() + host_setup_script(user, public_key)


def one_conv_script(commit: str) -> str:
    """As the box user, with a git bundle of `commit` on stdin: put the one-conv checkout at that commit.

    Prints `changed` when it was elsewhere. The folder never moves: the MCP entries and the bridge's
    service point into it.
    """
    return f"""set -e
file=$(mktemp); trap 'rm -f "$file"' EXIT; cat > "$file"
clone="$HOME/Documents/one-conv-cli"
[ -e "$clone/.git" ] || {{ git init -q "$clone"; git -C "$clone" remote add origin {REPO}; }}
if [ "$(git -C "$clone" rev-parse -q --verify HEAD)" != {commit} ]; then
  git -C "$clone" fetch -q "$file" '+refs/one-conv/changes/*:refs/one-conv/changes/*'
  git -C "$clone" checkout -q --detach {commit}
  echo changed
fi
"""


def codex_script(version: str = "") -> str:
    """As the box user, once Node.js is there: Codex, then every tool's version.

    Codex goes to ~/.local at `version`, ahead of any copy the image ships; without one, any copy will do.
    """
    wanted = f'[ "$(codex --version 2>/dev/null | cut -d" " -f2)" = {shlex.quote(version)} ]' if version else "command -v codex >/dev/null"
    package = shlex.quote(f"@openai/codex@{version or 'latest'}")
    return f"""set -e
export PATH=$HOME/.local/bin:$PATH
{wanted} || npm install -g --silent --prefix ~/.local {package} >/dev/null
for tool in {' '.join(TOOLS)}; do command -v "$tool" >/dev/null || missing="$missing $tool"; done
[ -z "$missing" ] || {{ echo "still missing after the installation:$missing" >&2; exit 1; }}
echo "uv $(uv --version | cut -d' ' -f2), claude $(claude --version | cut -d' ' -f1), codex $(codex --version | cut -d' ' -f2), node $(node --version), prek $(prek --version | cut -d' ' -f2)"
"""


def tools_script(name: str, email: str) -> str:
    """As the box user: uv, Claude Code, agy and Cursor as its spare tools, prek, git identity and the one-conv checkout."""
    # pipefail: bash succeeds on the empty script a failed download leaves it.
    return f"""set -eo pipefail
export PATH=$HOME/.local/bin:$PATH
command -v uv >/dev/null || {FETCH} https://astral.sh/uv/install.sh | sh >/dev/null
command -v claude >/dev/null || {FETCH} https://claude.ai/install.sh | bash >/dev/null
{harnesses.script("agy")}
{harnesses.script("cursor")}
command -v prek >/dev/null || uv tool install -q prek
git config --global user.name {shlex.quote(name)}
git config --global user.email {shlex.quote(email)}
mkdir -p ~/Documents ~/.local/bin
[ -d ~/Documents/one-conv-cli ] || git clone -q {REPO} ~/Documents/one-conv-cli
ln -sf ~/Documents/one-conv-cli/bin/one-conv ~/.local/bin/one-conv
touch ~/.bashrc
grep -q '{BASHRC_MARK}' ~/.bashrc || {{ printf '%s\\n' {shlex.quote(BASHRC_LINE)} | cat - ~/.bashrc > ~/.bashrc.tmp && mv ~/.bashrc.tmp ~/.bashrc; }}
"""


def accept_script(settings: list[str]) -> str:
    """As the box user: record in Claude Code's settings the warnings the person accepted where the box is set up.

    An answer the box already holds stays, so taking the acceptance back there lasts.
    """
    return f"""set -e
python3 - {shlex.join(settings)} <<'EOF'
import json, os, pathlib, sys
path = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or pathlib.Path.home() / ".claude") / "settings.json"
known = json.loads(path.read_text()) if path.exists() else {{}}
added = {{name: True for name in sys.argv[1:] if name not in known}}
if added:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".one-conv.tmp")
    partial.write_text(json.dumps(known | added, indent=2) + "\\n")
    partial.chmod(0o600)
    partial.replace(path)
EOF
"""


def user_script(name: str, email: str, codex: str = "") -> str:
    """As the box user, after `packages_script`: every tool an agent needs."""
    return tools_script(name, email) + codex_script(codex)


def git_identity() -> tuple[str, str]:
    read = lambda key: subprocess.run(["git", "config", "--global", key], capture_output=True, text=True).stdout.strip()
    return read("user.name"), read("user.email")
