"""Cross-check readiness evidence and keep failure reports free of terminal data."""

import pytest

from test_live_box_check import IDENTITY, check, proof, repairable, rows, world
from one_conv.live import box_check, box_probe, stub

__all__ = ["world", "repairable"]


def test_a_non_repository_cannot_be_ready(repairable, tmp_path):
    repairable.facts["git"] = IDENTITY
    assert check(repairable, tmp_path)["verdict"] != "ready"


def test_an_explicit_peer_cannot_repeat_the_caller(repairable, tmp_path):
    with pytest.raises(box_probe.CheckError):
        box_check.check("cloud", str(tmp_path), peer="mac", link=repairable, read=lambda _: stub.TITLE)


def test_kill_proof_must_be_answered_by_the_probe(world):
    world.answer_as = "cloud/claude:other"
    assert rows(world)[box_check.KILL_ROW].state == box_check.FAILED


def test_repair_invalidates_previous_restart_proof(world):
    world.facts["proofs"] = {"repaired": 2000, box_check.REBOOT_ROW: proof()}
    rows(world)
    assert "box-stop" in world.steps()


def test_logins_do_not_copy_the_pane_on_failure(world, monkeypatch):
    world.silent.add("claude:agent")
    original = world.call
    monkeypatch.setattr(world, "call", lambda node, kind, **fields: {"screen": "pane-canary"} if kind == "agent-screen"
                        else original(node, kind, **fields))
    assert "pane-canary" not in rows(world)["claude agent"].detail


def test_git_errors_do_not_echo_hook_output(monkeypatch):
    monkeypatch.setattr(box_probe, "run", lambda *args, **kwargs: (1, "hook-canary"))
    with pytest.raises(box_probe.CheckError) as failed:
        box_probe.git_identity()
    assert "hook-canary" not in str(failed.value)
