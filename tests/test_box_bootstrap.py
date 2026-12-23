"""scripts/box-bootstrap.py: the root script's ssh lockdown and the choice of public key."""

import importlib.machinery
import importlib.util
from pathlib import Path
import sys

import click
import pytest

from one_conv.live import box_setup

KEY = "ssh-ed25519 AAAAexample me@laptop"


@pytest.fixture
def bootstrap(monkeypatch):
    loader = importlib.machinery.SourceFileLoader("box_bootstrap", str(Path(__file__).parents[1] / "scripts" / "box-bootstrap.py"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    monkeypatch.setitem(sys.modules, loader.name, module)
    loader.exec_module(module)
    return module


def test_box_user_accepts_only_the_given_key(bootstrap):
    assert f"printf '%s\\n' '{KEY}' > /home/me/.ssh/authorized_keys" in bootstrap.root_script("me", KEY)


def test_root_keys_are_emptied(bootstrap):
    assert ": > /root/.ssh/authorized_keys" in bootstrap.root_script("me", KEY)


def test_scaleway_project_key_copy_is_masked(bootstrap):
    assert "systemctl mask scw-fetch-ssh-keys.service" in bootstrap.root_script("me", KEY)


def test_root_login_is_refused(bootstrap):
    assert "PermitRootLogin no" in bootstrap.root_script("me", KEY)


def test_firewall_lets_in_only_ssh(bootstrap):
    script = bootstrap.root_script("me", KEY)
    assert script.index("ufw default deny incoming") < script.index("ufw allow 22/tcp") < script.index("ufw --force enable")


def test_fail2ban_guards_ssh(bootstrap):
    assert "[sshd]\\nenabled = true" in bootstrap.root_script("me", KEY)


def test_public_key_reads_given_path(bootstrap, tmp_path):
    (tmp_path / "k.pub").write_text(KEY + "\n")
    assert bootstrap.public_key(str(tmp_path / "k.pub")) == KEY


def test_public_key_prefers_first_existing_default(bootstrap, tmp_path, monkeypatch):
    (tmp_path / "id_rsa.pub").write_text("ssh-rsa AAAA rsa\n")
    monkeypatch.setattr(bootstrap, "PUBLIC_KEYS", (str(tmp_path / "id_ed25519.pub"), str(tmp_path / "id_rsa.pub")))
    assert bootstrap.public_key(None) == "ssh-rsa AAAA rsa"


def test_public_key_missing_names_the_flag(bootstrap, tmp_path):
    with pytest.raises(click.ClickException, match="--key"):
        bootstrap.public_key(str(tmp_path / "none.pub"))


def test_packages_script_installs_no_firewall(bootstrap):
    assert "ufw" not in bootstrap.packages_script()


def test_packages_script_creates_no_user(bootstrap):
    assert "useradd" not in bootstrap.packages_script()


def test_packages_script_leaves_ssh_config_alone(bootstrap):
    assert "sshd_config" not in bootstrap.packages_script()


def test_linger_targets_the_sudo_caller(bootstrap):
    assert 'loginctl enable-linger "${SUDO_USER:?run through sudo}"' in bootstrap.linger_script()


def test_root_script_still_locks_down_after_packages(bootstrap):
    script = bootstrap.root_script("me", KEY)
    assert script.index("apt-get install -y -qq git") < script.index("PermitRootLogin no")


def test_no_host_setup_dry_run_touches_no_root_keys(bootstrap, monkeypatch):
    from click.testing import CliRunner
    monkeypatch.setattr(bootstrap, "git_identity", lambda: ("Me", "me@example.com"))
    result = CliRunner().invoke(bootstrap.main, ["box.example", "--no-host-setup"])
    assert "/root/.ssh/authorized_keys" not in result.output


def test_no_host_setup_runs_through_sudo_on_the_given_destination(bootstrap, monkeypatch):
    from click.testing import CliRunner
    calls = []
    monkeypatch.setattr(bootstrap, "git_identity", lambda: ("Me", "me@example.com"))
    monkeypatch.setattr(bootstrap, "ssh", lambda target, script, command="bash -s": calls.append((target, command)) or "ok")
    CliRunner().invoke(bootstrap.main, ["box.example", "--no-host-setup", "--yes"])
    assert calls == [("box.example", "sudo -n bash -s"), ("box.example", "bash -s")]


def test_bashrc_env_line_is_prepended(bootstrap):
    assert "| cat - ~/.bashrc > ~/.bashrc.tmp" in bootstrap.user_script("Me", "me@example.com")


def test_bashrc_env_line_sets_runtime_dir():
    assert 'XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"' in box_setup.BASHRC_LINE
