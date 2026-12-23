#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["click==8.3.3"]
# ///
"""Rebuild a cloud box's base over ssh: the tools every teleport needs, before any session-specific ones.

Runs on an Ubuntu VM reachable as root (first run) or as the box user with sudo (later runs):
installs the system packages, a user named like the local one (passwordless sudo, lingering so its
bridge runs without a login), uv, Claude Code, Codex, Node.js, prek, the Scaleway CLI, this machine's git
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
there, and for a Scaleway VM `one-conv live box add NODE --scaleway <id> --yes` here. A Coder workspace
needs none of this by hand: `one-conv live box create NODE --yes` does it all.
"""

import getpass
import logging
from pathlib import Path
import subprocess
import sys

import click

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from one_conv.live.box_setup import git_identity, linger_script, packages_script, root_script, user_script  # noqa: E402

logger = logging.getLogger("box-bootstrap")

PUBLIC_KEYS = ("~/.ssh/id_ed25519.pub", "~/.ssh/id_rsa.pub")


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
