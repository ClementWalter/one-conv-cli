"""Git objects travel without an origin login and never move the receiver's working tree."""

import json
import os
import tempfile
import threading
from pathlib import Path
from unittest.mock import Mock

import click
import pytest
from click.testing import CliRunner

from one_conv.live import bridge, check, code, code_cli, expose, hubclient, remote, transfer


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "test")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test")
    root = tmp_path / "project"
    root.mkdir()
    code.git(root, "init", "-b", "topic")
    (root / "note").write_text("first")
    code.git(root, "add", ".")
    code.git(root, "commit", "-m", "first")
    return root


@pytest.fixture
def local_transfer(monkeypatch):
    """Loop the public upload back into the receiving bridge without any relay."""
    monkeypatch.setattr(remote, "call", lambda node, kind, **fields: code.handle({"kind": kind, **fields}, "other/user"))
    monkeypatch.setattr(expose, "relay", Mock)
    opened = []

    def begin(receiver, expire):
        opened.append(receiver)
        return "transfer"

    def upload(ident, file):
        file.seek(0)
        opened[-1].received[0] = opened[-1].file.write(file.read())

    monkeypatch.setattr(transfer.Receiver, "begin", begin)
    monkeypatch.setattr(transfer, "upload", upload)
    return opened


@pytest.fixture
def checkout(repo, local_transfer):
    return Path(code.send("box", str(repo), checkout=True)["dir"])


def test_sent_commit_is_checked_out(repo, checkout):
    assert code.git(checkout, "rev-parse", "HEAD") == code.git(repo, "rev-parse", "HEAD")


@pytest.fixture
def nested(repo, local_transfer):
    child = repo / "child"
    child.mkdir()
    code.git(child, "init")
    code.git(child, "commit", "--allow-empty", "-m", "middle")
    leaf = child / "leaf"
    leaf.mkdir()
    code.git(leaf, "init")
    (leaf / "private").write_text("nested")
    code.git(leaf, "add", ".")
    code.git(leaf, "commit", "-m", "leaf")
    code.git(child, "submodule", "add", "./leaf", "leaf")
    code.git(child, "commit", "-am", "link")
    code.git(repo, "submodule", "add", "./child", "child")
    code.git(repo, "commit", "-am", "link")
    return Path(code.send("box", str(repo), checkout=True)["dir"])


def test_nested_private_submodules_need_no_origin(nested):
    assert (nested / "child" / "leaf" / "private").read_text() == "nested"


def test_check_uses_transferred_private_submodules(nested):
    slot = check.prepare(check.repo_at(str(nested)), code.git(nested, "rev-parse", "HEAD"), 0)
    assert (slot / "child" / "leaf" / "private").read_text() == "nested"


def test_check_restores_only_the_slots_private_submodule(nested):
    repo = check.repo_at(str(nested))
    head = code.git(nested, "rev-parse", "HEAD")
    slot = check.prepare(repo, head, 0)
    private = Path("child/leaf/private")
    (slot / private).write_text("left by a previous check")
    (nested / private).write_text("working")
    check.prepare(repo, head, 0)
    assert ((slot / private).read_text(), (nested / private).read_text()) == ("nested", "working")


def test_repeated_send_needs_no_objects(checkout, repo):
    with tempfile.TemporaryFile() as output:
        assert code._pack(output, repo, code.git(repo, "rev-parse", "HEAD"), code._refs(code._store(repo.name))) == 0


def test_new_commit_has_a_separate_worktree_but_one_object_store(repo, checkout):
    code.git(repo, "commit", "--allow-empty", "-m", "second")
    other = Path(code.send("box", str(repo), checkout=True)["dir"])
    assert (other != checkout, code.git(other, "rev-parse", "--git-common-dir")) == (
        True, code.git(checkout, "rev-parse", "--git-common-dir"))


def test_send_only_updates_remote_refs(repo, checkout):
    (checkout / "note").write_text("working")
    code.git(repo, "commit", "--allow-empty", "-m", "second")
    code.send("box", str(repo))
    assert (code.git(checkout, "rev-parse", "refs/remotes/other/topic"), (checkout / "note").read_text()) == (
        code.git(repo, "rev-parse", "HEAD"), "working")


def test_fetch_tested_change_id(repo, checkout):
    code.git(checkout, "commit", "--allow-empty", "-m", "on box")
    commit = code.git(checkout, "rev-parse", "HEAD")
    change = commit[:12]
    code.git(checkout, "update-ref", code.CHANGE + change, commit)
    code.fetch("box", str(repo), change)
    assert code.git(repo, "rev-parse", code.CHANGE + change) == commit


def test_success_closes_the_upload(checkout, local_transfer):
    assert local_transfer[0].file.closed


def test_send_command_uses_the_named_repository_outside_a_checkout(repo, checkout):
    group = click.Group("live")
    code_cli.add_code_commands(group)
    result = CliRunner().invoke(group, ["code", "send", "box", "--cwd", str(repo), "--json"])
    assert json.loads(result.output)["ref"] == "refs/remotes/other/topic"


def test_fetch_command_names_the_commit(repo, checkout, monkeypatch):
    monkeypatch.chdir(repo)
    group = click.Group("live")
    code_cli.add_code_commands(group)
    result = CliRunner().invoke(group, ["code", "fetch", "box", "--json"])
    assert json.loads(result.output)["commit"] == code.git(repo, "rev-parse", "HEAD")


def test_digest_failure_closes_the_upload(repo, local_transfer, monkeypatch):
    monkeypatch.setattr(transfer, "upload", lambda ident, file: None)
    with pytest.raises(remote.Refused, match="SHA-256"):
        code.send("box", str(repo))
    assert local_transfer[0].file.closed


def test_worker_checkout_end_to_end(relay_worker, repo, monkeypatch):
    """Set ONE_CONV_TEST_PACK_MB for a throughput run of the same Worker path."""
    size = int(os.environ.get("ONE_CONV_TEST_PACK_MB", "1"))
    with (repo / "data").open("wb") as file:
        for _ in range(size):
            file.write(os.urandom(1024 ** 2))
    code.git(repo, "add", "data")
    code.git(repo, "commit", "-m", "transfer")
    state = relay_worker.hub()
    target = hubclient.HubClient(relay_worker.url, state.add_token("target"), "target", timeout=40)
    source = hubclient.HubClient(relay_worker.url, state.add_token("source"), "source")
    monkeypatch.setattr(expose, "relay", lambda: target)
    monkeypatch.setattr(remote, "_relay", lambda: source)
    monkeypatch.setattr(bridge, "session_rows", lambda: [])
    bridge.save_preferences(accept_teleport=True)
    agent = bridge.Bridge(target, "target", bridge.Ingress(bridge.bridge_dir() / "ingress.db"))
    done = threading.Event()

    def receive():
        while not done.is_set():
            agent.step(wait=0.1)

    worker = threading.Thread(target=receive, daemon=True)
    worker.start()
    try:
        target_dir = remote.send_checkout("target", str(repo))
    finally:
        done.set()
        worker.join(timeout=5)
    assert code.git(Path(target_dir), "rev-parse", "HEAD") == code.git(repo, "rev-parse", "HEAD")


FULL = remote.Refused("hub refused (429): a node holds at most 8 exposures; stop one first")


def test_a_sender_waits_while_the_machine_receives_others(monkeypatch):
    monkeypatch.setattr(remote, "call", Mock(side_effect=[FULL, {"id": "x"}]))
    assert code._put("box", sleep=lambda seconds: None) == "x"


def test_a_sender_does_not_wait_forever(monkeypatch):
    monkeypatch.setattr(code, "TURN_SECONDS", -1)
    monkeypatch.setattr(remote, "call", Mock(side_effect=FULL))
    with pytest.raises(remote.Refused, match="at most 8"):
        code._put("box")


def test_another_refusal_is_not_waited_out(monkeypatch):
    monkeypatch.setattr(remote, "call", Mock(side_effect=remote.Refused("does not accept this request")))
    with pytest.raises(remote.Refused, match="does not accept"):
        code._put("box")
