# /// script
# requires-python = ">=3.12"
# ///
"""agy's sandbox on a Linux that lets only named programs create one."""

import json
import subprocess

import pytest

from one_conv.live import agy_sandbox, install, spawn


@pytest.fixture
def ubuntu(monkeypatch, tmp_path):
    """A machine that restricts user namespaces, with agy installed; returns the commands run through sudo."""
    (tmp_path / "switch").write_text("1\n")
    monkeypatch.setattr(agy_sandbox, "SWITCH", tmp_path / "switch")
    monkeypatch.setattr(agy_sandbox, "PROFILE", tmp_path / "profile")
    monkeypatch.setattr(agy_sandbox, "which", lambda name: str(tmp_path / "bin" / name))
    ran = []

    def run(command, input="", **options):
        ran.append(command)
        if command[2] == "tee":
            agy_sandbox.PROFILE.write_text(input)
        return subprocess.CompletedProcess(command, 0, "", "")
    monkeypatch.setattr(agy_sandbox.subprocess, "run", run)
    return ran


@pytest.mark.parametrize("value, found", [("1\n", True), ("0\n", False)])
def test_the_system_says_whether_it_restricts(ubuntu, value, found):
    agy_sandbox.SWITCH.write_text(value)
    assert agy_sandbox.restricted() is found


def test_a_system_without_the_switch_restricts_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(agy_sandbox, "SWITCH", tmp_path / "none")
    assert agy_sandbox.restricted() is False


def test_the_profile_is_missing_at_first(ubuntu):
    assert agy_sandbox.allowed() is False


def test_the_written_profile_is_found(ubuntu):
    agy_sandbox.allow()
    assert agy_sandbox.allowed() is True


def test_the_profile_is_loaded(ubuntu):
    agy_sandbox.allow()
    assert ubuntu[-1] == ["sudo", "-n", "apparmor_parser", "-r", str(agy_sandbox.PROFILE)]


def test_the_profile_names_agy_alone(ubuntu, tmp_path):
    agy_sandbox.allow()
    assert f'profile one-conv-agy "{(tmp_path / "bin" / "agy").resolve()}" ' in agy_sandbox.PROFILE.read_text()


def test_a_profile_for_an_agy_elsewhere_is_replaced(ubuntu):
    agy_sandbox.PROFILE.write_text(agy_sandbox.profile("/old/agy"))
    assert agy_sandbox.allowed() is False


def test_without_sudo_the_reason_is_said(ubuntu, monkeypatch):
    monkeypatch.setattr(agy_sandbox.subprocess, "run",
                        lambda command, **options: subprocess.CompletedProcess(command, 1, "", "a password is required"))
    with pytest.raises(RuntimeError, match="a password is required"):
        agy_sandbox.allow()


def test_the_install_offers_it_where_it_is_needed(ubuntu):
    assert [step for step in install.plan(["one-conv"]) if "sandbox" in step.summary]


def test_the_install_is_silent_elsewhere(ubuntu):
    agy_sandbox.SWITCH.write_text("0")
    assert not [step for step in install.plan(["one-conv"]) if "sandbox" in step.summary]


def _rules(mode: str) -> list[str]:
    argv = spawn.launch("agy", "b", "/w", [], mode).argv
    return json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"]


def test_an_unwatched_agy_may_read_the_board_from_the_shell():
    assert "command(one-conv board)" in _rules("yolo")


def test_a_watched_agy_asks_its_person():
    assert not [rule for rule in _rules("ask") if rule.startswith("command(")]


@pytest.mark.parametrize("runner", ["live run", "live check", "live spawn", "live swarm"])
def test_no_rule_lets_a_command_through_that_runs_others(runner):
    assert f"one-conv {runner}" not in spawn.OWN_COMMANDS
