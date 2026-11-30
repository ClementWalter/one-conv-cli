"""scripts/box-bootstrap.py: the root script's ssh lockdown and the choice of public key."""

import importlib.machinery
import importlib.util
from pathlib import Path
import sys

import click
import pytest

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
