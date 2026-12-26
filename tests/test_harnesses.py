"""Installing a coding tool without a person, here or on another machine, and saying which login is left."""

import json
import shutil
import subprocess

import pytest
from click.testing import CliRunner

from one_conv.live import harnesses, install, remote, spawn, spawn_remote
from one_conv.live.cli import build_live_group


@pytest.fixture
def bare(tmp_path, monkeypatch):
    """A machine whose PATH holds curl, whose download installs whatever `served` says, and no harness."""
    folder = tmp_path / "bin"
    folder.mkdir()

    def tool(name, text):
        (folder / name).write_text(f"#!/bin/sh\n{text}\n")
        (folder / name).chmod(0o755)
    for name in ("bash", "sh", "chmod", "grep"):
        (folder / name).symlink_to(shutil.which(name))
    tool("curl", f"echo 'echo > {folder}/agy; chmod +x {folder}/agy'")
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.setenv("HOME", str(tmp_path))
    return tool


def test_a_missing_harness_is_installed(bare):
    harnesses.install("agy")
    assert harnesses.installed("agy")


def test_the_command_that_installed_it_is_returned(bare):
    assert harnesses.install("agy") == harnesses.SCRIPTS["agy"]


def test_a_harness_that_is_there_is_left_alone(bare):
    bare("omp", "exit 0")
    assert harnesses.install("omp") == ""


def test_a_failed_download_is_an_error(bare):
    bare("curl", "echo 'no route' >&2; exit 6")
    with pytest.raises(harnesses.InstallError, match="no route"):
        harnesses.install("agy")


def test_codex_needs_npm(bare):
    with pytest.raises(harnesses.InstallError, match="npm is missing"):
        harnesses.install("codex")


def test_an_install_outside_the_path_is_said(bare, tmp_path):
    bare("curl", "exit 0")
    (tmp_path / ".local/bin").mkdir(parents=True)
    (tmp_path / ".local/bin/agy").write_text("")
    with pytest.raises(harnesses.InstallError, match="is not on PATH"):
        harnesses.install("agy")


@pytest.mark.parametrize("harness", spawn.SPAWNABLE)
def test_every_harness_can_be_installed_and_logged_in(harness):
    assert harness in harnesses.LOGINS and (harness in harnesses.SCRIPTS or harness in harnesses.PACKAGES)


@pytest.fixture
def first_start(tmp_path, monkeypatch):
    """Writes what agy records about its first start; None when it never started."""
    monkeypatch.setenv("ONE_CONV_AGY_HOME", str(tmp_path / "agy home"))

    def record(complete):
        if complete is not None:
            folder = tmp_path / "agy home" / "cache"
            folder.mkdir(parents=True)
            (folder / "onboarding.json").write_text(json.dumps(
                {"consumerOnboardingComplete": True, "enterpriseOnboardingComplete": False, "onboardingComplete": complete}, indent=2))
    return record


@pytest.mark.parametrize(("code", "complete", "login"), [
    (0, True, ""), (1, True, "agy login --no-browser && agy"), (0, False, "agy"), (0, None, "agy"), (1, None, "agy login --no-browser && agy"),
], ids=["ready", "signed out", "terms waiting", "never started", "new"])
def test_set_up_names_the_login_that_is_left(bare, first_start, monkeypatch, code, complete, login):
    bare("agy", f"exit {code}")
    first_start(complete)
    monkeypatch.setattr(install, "plan", lambda launcher: [])
    assert harnesses.set_up("agy", ["one-conv"])["login"] == login


def test_set_up_connects_the_harness(bare, monkeypatch):
    applied = []
    steps = [install.Step(name, "hooks", lambda: False, lambda name=name: applied.append(name)) for name in ("agy", "omp")]
    monkeypatch.setattr(install, "plan", lambda launcher: steps)
    harnesses.set_up("agy", ["one-conv"])
    assert applied == ["agy"]


def test_a_box_goes_on_without_a_spare_harness(bare):
    bare("curl", "exit 6")
    result = subprocess.run(["bash", "-c", "set -eo pipefail; " + harnesses.script("agy") + "\necho next"], capture_output=True, text=True)
    assert (result.stdout, result.stderr) == ("next\n", "agy could not be installed: nothing else depends on it\n")


# --- `live install` ---------------------------------------------------------------------------------


def cli(*args):
    return CliRunner().invoke(build_live_group(["one-conv"]), ["install", *args])


@pytest.fixture
def box_1(monkeypatch):
    """Another machine that installs agy and has no login for it; `asked` are the requests it got."""
    asked = []

    def call(node, kind, timeout=60, **fields):
        asked.append((node, kind, fields))
        return {"harness": "agy", "done": ["installed agy"], "login": "agy login --no-browser"}
    monkeypatch.setattr(remote, "call", call)
    return asked


def test_a_preview_asks_no_machine(box_1):
    cli("--harness", "agy", "--on", "box-1")
    assert box_1 == []


def test_a_harness_is_installed_on_another_machine(box_1):
    cli("--harness", "agy", "--on", "box-1", "--yes")
    assert box_1 == [("box-1", "harness-install", {"harness": "agy"})]


def test_the_login_left_to_the_person_is_printed(box_1):
    assert "run `agy login --no-browser` in a terminal on box-1" in cli("--harness", "agy", "--on", "box-1", "--yes").output


def test_another_machine_needs_one_harness():
    assert "--on and --json need --harness." in cli("--on", "box-1", "--yes").output


def test_a_request_installs_with_the_one_conv_on_disk(monkeypatch):
    done = {"harness": "agy", "done": [], "login": ""}
    monkeypatch.setattr(spawn_remote.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, json.dumps(done), ""))
    assert spawn_remote.handle({"kind": "harness-install", "harness": "agy"}, "mac/unknown") == done


def test_a_failed_request_says_why(monkeypatch):
    monkeypatch.setattr(spawn_remote.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1, "", "Error: no route\n"))
    with pytest.raises(remote.Refused, match="^no route$"):
        spawn_remote.handle({"kind": "harness-install", "harness": "agy"}, "mac/unknown")


def test_a_request_for_another_program_is_refused():
    with pytest.raises(remote.Refused, match="no coding tool"):
        spawn_remote.handle({"kind": "harness-install", "harness": "rm"}, "mac/unknown")
