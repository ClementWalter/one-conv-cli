#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["click==8.3.3"]
# ///
"""Rebuild a cloud box's base over ssh: the tools every teleport needs, before any session-specific ones.

Runs on an Ubuntu VM reachable as root (first run) or as the box user with sudo (later runs):
installs the system packages, a user named like the local one (passwordless sudo, lingering so its
bridge runs without a login), uv, Claude Code, Node.js, prek, the Scaleway CLI, this machine's git
identity and a one-conv checkout on PATH. Idempotent: re-running only fills what is missing.

It also locks ssh down: the box user accepts only this machine's public key, root cannot log in,
Scaleway's boot-time copy of every project key (scw-fetch-ssh-keys) is masked, and ufw lets in
only port 22, behind fail2ban. Project keys are often CI deploy keys that would otherwise be root
here. What a teleported session installs later stays on the
box's disk; logins (claude, gh, ...) are the person's and never travel.

With --no-host-setup, HOST is an ssh destination that already logs in as the box user (a Coder
workspace, an ssh config alias, a machine someone else manages): packages, Node.js and lingering go
through its sudo, then the user tools; the user account, the ssh lockdown, the firewall and the
Scaleway CLI are left to whoever runs the machine.

Then join it: `one-conv live invite NODE` here, `one-conv live join '<invite>' --accept-teleport --yes`
there, and for a Scaleway VM `one-conv live box add NODE --scaleway <id> --yes` here.
"""

import getpass
import logging
from pathlib import Path
import shlex
import subprocess

import click

logger = logging.getLogger("box-bootstrap")

REPO = "https://github.com/ClementWalter/one-conv-cli"
PACKAGES = "git tmux curl jq ripgrep sqlite3 build-essential unzip python3 ca-certificates gh"
NODE_MAJOR = 22
PUBLIC_KEYS = ("~/.ssh/id_ed25519.pub", "~/.ssh/id_rsa.pub")
# First line of ~/.bashrc: Ubuntu's returns early for the non-interactive shells `ssh host cmd` runs,
# and sessions not opened through logind (Coder's agent) get no XDG_RUNTIME_DIR for `systemctl --user`.
BASHRC_MARK = "# one-conv box env"
BASHRC_LINE = f'export PATH="$HOME/.local/bin:$PATH" XDG_RUNTIME_DIR="${{XDG_RUNTIME_DIR:-/run/user/$(id -u)}}"  {BASHRC_MARK}'


def packages_script() -> str:
    """As root: the system packages and Node.js every box needs, whoever manages the machine."""
    return f"""set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq {PACKAGES} >/dev/null
if ! command -v node >/dev/null || [ "$(node -p 'process.versions.node.split(".")[0]')" -lt {NODE_MAJOR} ]; then
  curl -fsSL https://deb.nodesource.com/setup_{NODE_MAJOR}.x | bash - >/dev/null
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


def user_script(name: str, email: str) -> str:
    """As the box user: uv, Claude Code, prek, git identity and the one-conv checkout."""
    return f"""set -e
export PATH=$HOME/.local/bin:$PATH
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1
command -v claude >/dev/null || curl -fsSL https://claude.ai/install.sh | bash >/dev/null 2>&1
command -v prek >/dev/null || uv tool install -q prek
git config --global user.name {shlex.quote(name)}
git config --global user.email {shlex.quote(email)}
mkdir -p ~/Documents ~/.local/bin
[ -d ~/Documents/one-conv-cli ] || git clone -q {REPO} ~/Documents/one-conv-cli
ln -sf ~/Documents/one-conv-cli/bin/one-conv ~/.local/bin/one-conv
touch ~/.bashrc
grep -q '{BASHRC_MARK}' ~/.bashrc || {{ printf '%s\\n' {shlex.quote(BASHRC_LINE)} | cat - ~/.bashrc > ~/.bashrc.tmp && mv ~/.bashrc.tmp ~/.bashrc; }}
echo "uv $(uv --version | cut -d' ' -f2), claude $(claude --version | cut -d' ' -f1), node $(node --version), prek $(prek --version | cut -d' ' -f2)"
"""


def ssh(target: str, script: str, command: str = "bash -s") -> str:
    result = subprocess.run(["ssh", "-o", "StrictHostKeyChecking=accept-new", target, command], input=script,
                            capture_output=True, text=True, timeout=1200)
    if result.returncode:
        raise click.ClickException(f"{target}: {result.stderr.strip()[-2000:]}")
    return result.stdout.strip()


def as_root(host: str, user: str, script: str) -> str:
    """The box user through sudo once root login is locked; root on a fresh VM, where that user does not exist yet."""
    probe = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", f"{user}@{host}",
                            "sudo -n true"], capture_output=True, text=True, timeout=60)
    if probe.returncode == 0:
        return ssh(f"{user}@{host}", script, "sudo bash -s")
    return ssh(f"root@{host}", script)


def public_key(path: str | None) -> str:
    """The key this machine logs in with: the one given, else the first of PUBLIC_KEYS that exists."""
    for candidate in [path] if path else PUBLIC_KEYS:
        key = Path(candidate).expanduser()
        if key.is_file():
            return key.read_text().strip()
    raise click.ClickException(f"no public key found ({path or ', '.join(PUBLIC_KEYS)}); pass --key")


def git_identity() -> tuple[str, str]:
    read = lambda key: subprocess.run(["git", "config", "--global", key], capture_output=True, text=True).stdout.strip()
    return read("user.name"), read("user.email")


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.argument("host")
@click.option("--user", default=getpass.getuser(), show_default=True, help="The box user to create.")
@click.option("--key", "key_path", default=None, help="Public key the box user accepts (default: ~/.ssh/id_ed25519.pub, else id_rsa.pub).")
@click.option("--no-host-setup", is_flag=True,
              help="HOST is a working ssh destination (e.g. claudine.coder): install through it with sudo; "
                   "create no user, leave ssh, the firewall and scw alone.")
@click.option("--yes", is_flag=True, help="Run it. Without it, only prints the scripts.")
def main(host: str, user: str, key_path: str | None, no_host_setup: bool, yes: bool) -> None:
    """Install a cloud box's base on HOST (an ssh host reachable as root, or as USER with sudo).

    \b
    Examples:
      box-bootstrap.py 51.15.0.1 --yes                     # fresh Scaleway VM, reachable as root
      box-bootstrap.py claudine.coder --no-host-setup --yes  # a Coder workspace, as its own user
    """
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    name, email = git_identity()
    if no_host_setup:
        script = packages_script() + linger_script()
        if not yes:
            click.echo(f"# sudo on {host}\n{script}\n# as {host}\n{user_script(name, email)}")
            click.echo("DRY-RUN: re-run with --yes to install.")
            return
        ssh(host, script, "sudo -n bash -s")
        logger.info("%s: system packages, Node.js and lingering ready (host setup left alone)", host)
        logger.info("%s: %s", host, ssh(host, user_script(name, email)))
        return
    script = root_script(user, public_key(key_path))
    if not yes:
        click.echo(f"# as root@{host}\n{script}\n# as {user}@{host}\n{user_script(name, email)}")
        click.echo("DRY-RUN: re-run with --yes to install.")
        return
    as_root(host, user, script)
    logger.info("%s: system packages, Node.js, scw, user %s and the ssh lockdown ready", host, user)
    logger.info("%s: %s", host, ssh(f"{user}@{host}", user_script(name, email)))

if __name__ == "__main__":
    main()
