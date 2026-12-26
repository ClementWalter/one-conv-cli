#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "pytest==9.1.1",
#     "pytest-xdist==3.8.0",
#     "click==8.3.3",
#     "websockets==17.2",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""`live box check`: verdicts, what each row accepts as proof, and when the disruptive rows may run."""

import json
import os
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from one_conv.live import box, box_check, box_probe, bridge, router, spawn, stub
from one_conv.live.box_check import FAILED, MISSING, OK, PEER_ROW, Row
from one_conv.live.model import LiveSession, envelope

COMMIT = "a" * 40
IDENTITY = "Ada <author>"
WORD = "0123456789ab"


class Unreachable(RuntimeError):
    pass


class Refused(RuntimeError):
    pass


def bridge_facts(**changes) -> dict:
    return {"node": "cloud", "pid": 10, "started": 1020.0, "service": True, "linger": True, "boot": "boot-1",
            "booted": 1000.0, "unit": "u1", "unit_changed": 500.0, "code": "c1", "code_changed": 500.0, **changes}


def make_facts(**changes) -> dict:
    return {"bridge": bridge_facts(), "tools": {tool: "24.0.0" for tool in box_probe.TOOLS},
            "logins": {"claude": True, "codex": True}, "git": IDENTITY, "git_error": "", "proofs": {}, "sessions": [], "others": [], "probes": [],
            "folder": "/box/check", "repository": {"dir": "/box/app", "head": COMMIT, "submodules": 1, "wrong": []},
            **changes}


class World:
    """A scripted box, its peer and the caller's test session: every question is answered unless told otherwise."""

    Unreachable, Refused = Unreachable, Refused

    def __init__(self):
        self.facts = make_facts()
        self.calls: list[tuple[str, str, dict]] = []
        self.answers: list[str] = []
        self.silent: set[str] = set()
        self.refusal = False
        self.files = []
        self.arrivals = 1
        self.sender = ""
        self.activities = []
        self.answer_as = ""
        self.fail_step = ""
        self.route = "mac/claude:me"
        self.address = "claude:me"

    # The caller's session.
    def ask(self, to, word):
        if to.rpartition("/")[2] not in self.silent:
            self.answers.append((stub.answer(word), self.answer_as or to))

    def heard(self, body, wait=0):
        return [sender for text, sender in self.answers if text == body]

    # The relay.
    def broker(self, node=""):
        return "broker"

    def call(self, node, kind, timeout=60, **fields):
        step = fields.get("step", kind)
        self.calls.append((node, step, fields))
        if step == self.fail_step:
            raise Refused(f"{step} was refused")
        if step == "box-list":
            return {"identity": IDENTITY,
                    "boxes": [{"node": key, "env": ["CLAUDE_CODE_OAUTH_TOKEN"]} for key in ("cloud", "other")]}
        if step == "activity":
            if self.activities:
                return self.activities.pop(0)
            return {"sessions": self.facts["sessions"], "others": self.facts["others"], "probes": []}
        if step == "facts":
            return json.loads(json.dumps(self.facts))
        if step == "probe-start":
            return {"address": f"claude:stub-{node}", "tmux": f"check-stub-{node}"}
        if step == "probe-agent":
            return {"address": f"{fields['harness']}:agent", "tmux": f"agent-{fields['harness']}"}
        if step == "credential-files":
            return {"count": len(self.files), "files": self.files}
        if step == "probe-refused":
            return {"refused": self.refusal}
        if step == "probe-ask":
            self.asked = fields["to"]
            return {"status": "stored"}
        if step == "probe-heard":
            if fields["body"].startswith("one-conv check"):
                return {"from": [self.sender or self.route] * self.arrivals}
            return {"from": [] if fields["address"] in self.silent else [self.last_target(node, fields["address"])]}
        if step == "bridge-kill":
            self.facts["bridge"]["pid"] += 1
            return {"pid": self.facts["bridge"]["pid"] - 1, "after": 10}
        if step == "box-start":
            self.facts["bridge"]["boot"] = f"boot-{1 + self.steps().count('box-start')}"
        return {"id": "p1", "found": True, "dir": "/box/app", "screen": "Please run /login"}

    def last_target(self, node, address):
        return next(fields["to"] for where, step, fields in reversed(self.calls)
                    if where == node and step == "probe-ask" and fields["address"] == address)

    def steps(self) -> list[str]:
        return [step for _, step, _ in self.calls]


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(box_probe, "board_has", lambda text: True)
    monkeypatch.setattr(box_probe, "board_post", lambda text: {"id": "p2"})
    monkeypatch.setattr(box_probe, "board_remove", lambda post: {})
    monkeypatch.setattr(box_check, "RETURN_SECONDS", 0.2)
    return World()


def rows(world, **options) -> dict[str, Row]:
    settings = {"peer": "other", "commit": COMMIT, "identity": IDENTITY, "digest": "c1", "cwd": "/work/app",
                "read": lambda route: stub.TITLE, "sleep": lambda seconds: None, **options}
    return {row.name: row for row in box_check.Checker("cloud", world, world, **settings).run()}


# --- verdicts ---

@pytest.mark.parametrize(("states", "expected"), [
    ({"tools": OK, PEER_ROW: OK}, "ready"),
    ({"tools": FAILED, PEER_ROW: OK}, "failed"),
    ({"tools": OK, PEER_ROW: MISSING}, "unproven"),
    ({"tools": FAILED, PEER_ROW: MISSING}, "failed"),
    ({"tools": MISSING, PEER_ROW: OK}, "failed"),
    ({"tools": OK, PEER_ROW: FAILED}, "failed"),
], ids=["all", "one failed", "no peer", "failed and no peer", "another row missing", "peer silent"])
def test_verdict(states, expected):
    assert box_check.verdict([Row(name, state) for name, state in states.items()]) == expected


@pytest.mark.parametrize("state", [MISSING, FAILED])
def test_only_a_ready_box_is_called_ready(state):
    found = [Row(PEER_ROW, state, "silent")]
    report = {"node": "cloud", "verdict": box_check.verdict(found), "rows": [vars(row) for row in found]}
    assert "ready" not in "\n".join(box_check.lines(report))


def test_a_working_box_is_ready(world):
    assert box_check.verdict(list(rows(world).values())) == "ready"


def test_the_claude_mode_note_names_the_alternative(world):
    world.facts["claude_yolo"] = False
    assert rows(world)["claude yolo mode"].detail == "not accepted by the user on this machine; --mode auto works"


def test_an_accepted_claude_mode_is_reported(world):
    world.facts["claude_yolo"] = True
    assert rows(world)["claude yolo mode"].detail == "accepted by the user on this machine"


def test_a_codex_only_check_omits_the_claude_mode_note(world):
    world.facts["claude_yolo"] = False
    assert "claude yolo mode" not in rows(world, harnesses=("codex",))


@pytest.mark.parametrize("peer, expected", [("other", 0), ("", 3)])
def test_the_claude_mode_note_does_not_change_the_exit_code(world, peer, expected):
    world.facts["claude_yolo"] = False
    assert box_check.EXIT[box_check.verdict(list(rows(world, peer=peer).values()))] == expected


def test_a_first_box_is_unproven(world):
    assert box_check.verdict(list(rows(world, peer="").values())) == "unproven"


# --- facts ---

@pytest.mark.parametrize(("change", "row", "words"), [
    ({"bridge": bridge_facts(node="old")}, "bridge", "it runs as node old"),
    ({"bridge": bridge_facts(linger=False)}, "bridge", "lingering is off"),
    ({"bridge": bridge_facts(code_changed=2000.0)}, "bridge", "older one-conv code"),
    ({"bridge": bridge_facts(code="c0")}, "one-conv version", "the box runs c0"),
    ({"tools": {**make_facts()["tools"], "tmux": ""}}, "tools", "tmux is missing"),
    ({"tools": {**make_facts()["tools"], "node": "v18.1.0"}}, "tools", "node v18.1.0 is older"),
    ({"git": "root <other>"}, "git identity", "commits as root <other>"),
    ({"repository": {"dir": "/box/app", "head": "b" * 40, "submodules": 0, "wrong": []}}, "repository", "is at bbbbbbbbbbbb"),
    ({"repository": {"dir": "/box/app", "head": COMMIT, "submodules": 2, "wrong": ["lib/deep"]}}, "repository", "lib/deep"),
    ({"logins": {"claude": False, "codex": True}}, "claude login", "not logged in"),
], ids=["wrong node", "no linger", "stale bridge", "other version", "missing tool", "old node", "git identity",
        "other commit", "nested submodule", "no login"])
def test_a_wrong_fact_is_named(world, change, row, words):
    world.facts.update(change)
    assert words in rows(world)[row].detail


def test_a_missing_login_names_the_command_that_fixes_it(world):
    world.facts["logins"]["codex"] = False
    assert rows(world)["codex login"].fix == "on the box: codex login --device-auth"


def test_no_agent_is_started_without_its_login(world):
    world.facts["logins"] = {}
    rows(world)
    assert "probe-agent" not in world.steps()


@pytest.mark.parametrize(("error", "words"), [(Unreachable, "no answer"), (Refused, "it refused the check")])
def test_a_silent_bridge_and_a_refusing_one_read_differently(world, error, words):
    def call(*_, **__):
        raise error("x")
    world.call = call
    assert rows(world)["bridge"].detail.startswith(words)


# --- messages ---

def test_a_message_without_an_answer_fails(world):
    world.silent.add("claude:stub-cloud")
    assert rows(world)["message caller -> box"].state == FAILED


def test_an_answer_from_another_session_fails(world):
    world.answer_as = "cloud/claude:impostor"
    assert rows(world)["message caller -> box"].state == FAILED


def test_an_agent_that_registers_but_never_answers_fails(world):
    world.silent.add("claude:agent")
    assert rows(world)["claude agent"].state == FAILED


def test_a_silent_agent_leaves_the_transport_row_ok(world):
    world.silent.add("claude:agent")
    assert rows(world)["message caller -> box"].state == OK


def test_a_silent_agent_is_stopped(world):
    world.silent.add("claude:agent")
    rows(world, harnesses=("claude",))
    assert any(step == "probe-stop" and fields["address"] == "claude:agent" for _, step, fields in world.calls)


def test_one_broken_step_hides_no_other_row(world):
    world.fail_step = "board-post"
    assert {name for name, row in rows(world).items() if row.state == FAILED} == {"board"}


def test_an_unexpected_error_fails_its_row_only(world):
    def read(route):
        raise KeyError("turns")
    assert {name for name, row in rows(world, read=read).items() if row.state == FAILED} == {"transcripts"}


def test_a_box_is_not_its_own_peer(world, tmp_path):
    with pytest.raises(box_probe.CheckError):
        box_check.check("cloud", str(tmp_path), peer="cloud", link=world)


def test_test_sessions_are_ended_when_a_step_fails(world):
    world.fail_step = "probe-ask"
    rows(world)
    assert world.steps().count("probe-stop") == world.steps().count("probe-start") + world.steps().count("probe-agent")


# --- another box ---

def test_only_a_test_session_is_addressed_on_the_peer(world):
    rows(world)
    assert {fields["to"] for _, step, fields in world.calls if step == "probe-ask" and fields["to"].startswith("other/")} \
        == {"other/claude:stub-other"}


def test_a_second_box_completes_the_first_ones_row(world):
    rows(world)
    assert any(node == "other" and step == "proof-save" and fields["row"] == PEER_ROW for node, step, fields in world.calls)


def test_a_box_proven_by_a_later_one_needs_no_peer(world):
    world.facts["proofs"] = {PEER_ROW: {"code": "c1", "unit": "u1", "boot": "boot-0", "at": 1, "peer": "other"}}
    assert rows(world, peer="")[PEER_ROW].state == OK


@pytest.fixture
def vanished_peer(world, monkeypatch):
    call = world.call

    def disappearing(node, kind, **fields):
        if node == "vanished" and fields.get("step") == "probe-start":
            raise Unreachable("lease expired")
        return call(node, kind, **fields)

    monkeypatch.setattr(world, "call", disappearing)
    return world


def test_a_peer_that_disappears_leaves_the_exchange_unproven(vanished_peer):
    report = rows(vanished_peer, peer="vanished")
    assert box_check.EXIT[box_check.verdict(list(report.values()))] == 3


def test_a_missing_peer_is_named(vanished_peer):
    assert "vanished" in rows(vanished_peer, peer="vanished")[PEER_ROW].detail


def test_the_next_online_peer_can_prove_the_exchange(vanished_peer):
    report = rows(vanished_peer, peer="", peers=lambda: ("vanished", "spare"))
    assert report[PEER_ROW].state == OK


def test_an_exchange_names_every_peer_tried(vanished_peer):
    detail = rows(vanished_peer, peer="", peers=lambda: ("vanished", "spare"))[PEER_ROW].detail
    assert ("vanished" in detail, "spare/" in detail) == (True, True)


@pytest.fixture
def dropped_route(world, monkeypatch):
    call = world.call

    def dropping(node, kind, **fields):
        if fields.get("step") == "probe-ask" and fields["to"].startswith("other/"):
            return {"from": []}
        return call(node, kind, **fields)
    monkeypatch.setattr(world, "call", dropping)
    return world


def test_a_peer_that_answers_the_caller_exposes_a_broken_route(dropped_route):
    assert rows(dropped_route)[PEER_ROW].state == FAILED


def test_a_peer_silent_to_both_machines_cannot_disprove_the_route(dropped_route):
    dropped_route.silent.add("claude:stub-other")
    assert rows(dropped_route)[PEER_ROW].state == MISSING


def test_a_broken_route_is_not_hidden_by_another_working_peer(dropped_route):
    assert rows(dropped_route, peer="", peers=lambda: ("other", "spare"))[PEER_ROW].state == FAILED


def test_a_successful_fallback_reports_the_first_peers_cleanup_failure(dropped_route, monkeypatch):
    dropped_route.silent.add("claude:stub-other")
    call = dropped_route.call

    def refuse_stop(node, kind, **fields):
        if node == "other" and fields.get("step") == "probe-stop":
            raise Refused("could not stop")
        return call(node, kind, **fields)
    monkeypatch.setattr(dropped_route, "call", refuse_stop)
    row = rows(dropped_route, peer="", peers=lambda: ("other", "spare"))[PEER_ROW]
    report = {"node": "cloud", "verdict": box_check.verdict([row]), "rows": [vars(row)]}
    assert (row.state, box_check.lines(report)[1].strip()) == (
        OK, "warning: could not confirm cleanup of check-stub-other on other")


def test_agents_finish_before_the_kill_and_restart(world):
    rows(world)
    last_agent = max(i for i, (_, step, fields) in enumerate(world.calls)
                     if step == "probe-stop" and fields["address"].endswith(":agent"))
    assert last_agent < world.steps().index("bridge-kill") < world.steps().index("box-stop")


def test_a_broker_is_discovered_only_once(repairable, tmp_path, monkeypatch):
    requests = []
    monkeypatch.setattr(repairable, "broker", lambda node="": requests.append(node) or "broker")
    box_check.check("cloud", str(tmp_path), link=repairable, read=lambda _: stub.TITLE)
    assert requests == ["cloud"]


def test_the_text_report_shows_each_rows_time():
    report = {"node": "cloud", "verdict": "ready", "rows": [vars(Row("tools", OK, "found", seconds=2.5))]}
    assert "2.5s" in box_check.lines(report)[0]


def test_elapsed_time_uses_the_checks_clock(world):
    ticks = iter([1.5, 5.0])
    checker = box_check.Checker("cloud", world, world, clock=lambda: next(ticks))
    assert checker.attempt("board", lambda: Row("board", OK)).seconds == 3.5


def test_a_failed_login_after_restart_prevents_readiness(world, monkeypatch):
    call = world.call

    def changed(node, kind, **fields):
        if kind == "box-start":
            world.facts["logins"]["claude"] = False
        return call(node, kind, **fields)
    monkeypatch.setattr(world, "call", changed)
    assert rows(world)["claude login"].state == FAILED


class Hub:
    node = "mac"

    def request(self, *_):
        return {"nodes": [{"node": name, "online": name != "off"} for name in ("cloud", "mac", "stranger", "off", "spare")]}


def test_the_peer_is_a_registered_box_that_is_online(world):
    box.save({name: box.Box(name, "coder", f"me/{name}", "") for name in ("cloud", "off", "spare")})
    assert list(box_check.online_peers("cloud", world, Hub())) == ["spare"]


def test_a_legacy_box_does_not_hide_a_broker_peer(world, monkeypatch):
    box.save({"spare": box.Box("spare", "scaleway", "legacy", "")})
    monkeypatch.setattr(world, "call", lambda *args: {"boxes": [{"node": "stranger"}]})
    assert list(box_check.online_peers("cloud", world, Hub())) == ["stranger"]


@pytest.mark.parametrize("target", ["cloud", "other"])
def test_a_legacy_vm_cannot_be_a_target_or_peer(repairable, tmp_path, target):
    box.save({target: box.Box(target, "scaleway", "legacy", "")})
    with pytest.raises(box_probe.CheckError):
        check(repairable, tmp_path, repairing=True)


def test_a_machine_nobody_registered_as_a_box_is_never_the_peer(world):
    box.save({"cloud": box.Box("cloud", "coder", "me/cloud", "")})
    assert list(box_check.online_peers("cloud", world, Hub())) == []


# --- the bridge killed ---

def proof(**changes) -> dict:
    return {"code": "c1", "unit": "u1", "boot": "boot-1", "at": 1, **changes}


def test_a_valid_proof_spares_the_bridge(world):
    world.facts["proofs"] = {box_check.KILL_ROW: proof(), box_check.REBOOT_ROW: proof()}
    rows(world)
    assert "bridge-kill" not in world.steps()


@pytest.mark.parametrize("changed", [{"code": "c0"}, {"unit": "u0"}, {"boot": "boot-0"}])
def test_the_bridge_is_killed_again_once_code_unit_or_boot_changed(world, changed):
    world.facts["proofs"] = {box_check.KILL_ROW: proof(**changed), box_check.REBOOT_ROW: proof()}
    rows(world)
    assert "bridge-kill" in world.steps()


def test_a_message_that_arrives_twice_after_the_kill_fails(world):
    world.arrivals = 2
    assert rows(world)[box_check.KILL_ROW].detail.endswith("arrived 2 times")


# --- the VM restarted ---

def test_the_first_boot_needs_a_restart(world):
    rows(world)
    assert "box-stop" in world.steps()


def test_a_boot_the_bridge_started_at_by_itself_is_the_proof(world):
    world.facts["proofs"] = {box_check.REBOOT_ROW: proof(boot="prior")}
    rows(world)
    assert "box-stop" not in world.steps()


@pytest.mark.parametrize("change", [{"unit_changed": 1010.0}, {"started": 1500.0}],
                         ids=["unit newer than the boot", "bridge started late"])
def test_a_boot_that_proves_nothing_is_repeated(world, change):
    world.facts["proofs"] = {box_check.REBOOT_ROW: proof(boot="prior")}
    world.facts["bridge"].update(change)
    rows(world)
    assert "box-stop" in world.steps()


def test_new_code_does_not_void_the_restart(world):
    world.facts["bridge"]["started"] = 1500.0
    world.facts["proofs"] = {box_check.REBOOT_ROW: proof(code="c0")}
    rows(world)
    assert "box-stop" not in world.steps()


def test_a_repaired_bridge_did_not_come_back_by_itself(world):
    world.facts["proofs"] = {"repaired": 1010.0, box_check.REBOOT_ROW: proof(boot="prior")}
    rows(world)
    assert "box-stop" in world.steps()


@pytest.mark.parametrize("work", [{"sessions": ["codex:busy"]}, {"others": ["tmux tests"]}, {"others": ["login ada"]}],
                         ids=["agent", "tmux session", "person"])
def test_a_box_in_use_is_never_restarted(world, work):
    world.facts.update(work)
    rows(world, fresh_reboot=True)
    assert "box-stop" not in world.steps()


def test_a_restart_that_agents_prevent_is_a_failed_row(world):
    world.facts["bridge"]["unit_changed"] = 1010.0
    world.facts["sessions"] = ["codex:busy"]
    assert rows(world)[box_check.REBOOT_ROW].state == FAILED


def test_a_vm_that_kept_its_boot_id_was_not_restarted(world, monkeypatch):
    call = world.call
    monkeypatch.setattr(world, "call", lambda node, kind, **fields: {} if kind == "box-start" else call(node, kind, **fields))
    assert rows(world, fresh_reboot=True)[box_check.REBOOT_ROW].state == FAILED


# --- repair ---

@pytest.fixture
def repairable(world, monkeypatch):
    """A box whose git identity is wrong until `box-repair`; the whole command runs against it."""
    world.facts["git"] = "root <other>"
    call = world.call

    def repairing(node, kind, **fields):
        if kind == "box-repair":
            world.facts["git"] = IDENTITY
        return call(node, kind, **fields)
    monkeypatch.setattr(world, "call", repairing)
    monkeypatch.setattr(box_check, "CallerProbe", lambda node: world)
    monkeypatch.setattr(world, "send_checkout", lambda *args: None, raising=False)
    monkeypatch.setattr(world, "close", lambda: None, raising=False)
    monkeypatch.setattr(box_check.hubclient, "configured", Hub)
    monkeypatch.setattr(box_check.box_setup, "git_identity", lambda: ("Ada", "author"))
    monkeypatch.setattr(box_probe, "code_digest", lambda: "c1")
    monkeypatch.setattr(box_check.time, "sleep", lambda seconds: None)
    return world


def check(world, tmp_path, **options) -> dict:
    return box_check.check("cloud", str(tmp_path), peer="other", link=world, read=lambda route: stub.TITLE, **options)


def test_a_repaired_box_is_checked_again(repairable, tmp_path, monkeypatch):
    monkeypatch.setattr(box_check.box_create, "_git", lambda *_: COMMIT)
    assert check(repairable, tmp_path, repairing=True)["verdict"] == "ready"


def test_a_brokered_box_uses_the_renting_machines_git_identity(repairable, tmp_path, monkeypatch):
    monkeypatch.setattr(box_check.box_setup, "git_identity", lambda: ("Another", "caller"))
    repairable.facts["git"] = IDENTITY
    report = check(repairable, tmp_path)
    assert next(row for row in report["rows"] if row["name"] == "git identity")["state"] == OK


def test_a_broker_without_identity_needs_an_update(repairable, tmp_path, monkeypatch):
    monkeypatch.setattr(repairable, "call", lambda *_: {"boxes": [{"node": "cloud", "env": []}]})
    with pytest.raises(box_check.CheckError, match="update one-conv on broker"):
        check(repairable, tmp_path)


def test_an_absent_git_identity_never_matches():
    assert box_check.git_row({"git": " <>"}, " <>").state == FAILED


def test_nothing_is_repaired_unless_asked(repairable, tmp_path):
    check(repairable, tmp_path)
    assert "box-repair" not in repairable.steps()


# --- the box's side ---

def test_a_login_is_tried_in_the_agents_environment(tmp_path):
    program = tmp_path / "claude"
    program.write_text('#!/usr/bin/env python3\nimport os, sys\nsys.exit(os.getenv("TOKEN") != "set")\n')
    program.chmod(0o755)
    env = {"PATH": f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin", "TOKEN": "set"}
    assert box_probe.login_status(env)["claude"] == "accepted"


@pytest.mark.parametrize(("status", "expected"), [
    ("personal access token metadata request failed with status 403 Forbidden", "refused"),
    ("status: 401 Unauthorized", "refused"),
    ("failed to decode PAT JWT: invalid JWT format", "malformed"),
    ("connection timed out", "unknown"),
])
def test_login_status_distinguishes_a_refusal_from_a_network_error(monkeypatch, status, expected):
    monkeypatch.setattr(box_probe, "run", lambda *_: (1, status))
    assert box_probe.login_status({})["codex"] == expected


@pytest.mark.parametrize(("line", "refused"), [
    ("∷ Please run /login · API Error: 401 OAuth access token is invalid.", True),
    ("API Error: 403 Forbidden", True),
    ("API Error: 503 Service Unavailable", False),
    ("A brief quoting API Error: 401", False),
])
def test_refused_turn_uses_the_harness_error_only(monkeypatch, line, refused):
    monkeypatch.setattr(spawn, "screen", lambda *_, **kw: line)
    assert box_probe.refused_turn("probe") is refused


@pytest.fixture
def refused_claude(world):
    world.silent.add("claude:agent")
    world.refusal = True
    return rows(world, references={"CLAUDE_CODE_OAUTH_TOKEN": "op://test/box/login"})["claude login"]


def test_a_refused_turn_overrides_successful_login_status(refused_claude):
    assert refused_claude.state == FAILED


@pytest.mark.parametrize("part", ["CLAUDE_CODE_OAUTH_TOKEN", "op://test/box/login", "claude setup-token",
                                  "one-conv live box start cloud --yes"])
def test_a_refused_claude_token_names_the_renewal_steps(refused_claude, part):
    assert part in refused_claude.fix


def test_a_refused_codex_status_names_the_reference(world):
    world.facts.update(logins={"codex": False}, login_status={"codex": "refused"})
    assert "op://test/box/access" in rows(world, references={"CODEX_ACCESS_TOKEN": "op://test/box/access"})["codex login"].fix


def test_an_unanswered_turn_does_not_prove_a_token_was_refused(world):
    world.silent.add("claude:agent")
    assert "refused" not in rows(world)["claude login"].detail


def test_a_malformed_token_is_diagnosed_locally(world):
    world.facts.update(logins={"codex": False}, login_status={"codex": "malformed"})
    assert "malformed" in rows(world)["codex login"].detail


def test_a_broker_keeps_the_reference_local(world):
    world.facts.update(logins={"codex": False}, login_status={"codex": "refused"})
    assert "On the broker, run" in rows(world, references={"CODEX_ACCESS_TOKEN": ""})["codex login"].fix


@pytest.mark.parametrize("folder", [".codex", ".claude"])
def test_a_credential_across_a_read_boundary_reports_only_the_filename(tmp_path, monkeypatch, folder):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(box_probe, "agent_env", lambda: {"FIELD": "canary"})
    path = tmp_path / folder / "nested" / "snapshot"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\x00" * (1024 * 1024 - 2) + b"canary")
    assert box_probe.credential_files(["FIELD"]) == {"count": 1, "files": [f"{folder}/nested/snapshot"]}


def test_a_credential_in_the_filename_is_not_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(box_probe, "agent_env", lambda: {"FIELD": "canary"})
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "canary").write_bytes(b"canary")
    assert box_probe.credential_files(["FIELD"])["files"] == ["[redacted]"]


def test_a_missing_credential_cannot_prove_the_files_are_clean(monkeypatch):
    monkeypatch.setattr(box_probe, "agent_env", lambda: {})
    with pytest.raises(box_probe.CheckError, match="configured variables"):
        box_probe.credential_files(["FIELD"])


def test_a_file_holding_a_credential_prevents_readiness(world):
    world.files = [".codex/snapshot"]
    assert box_check.verdict(list(rows(world, references={"FIELD": ""}).values())) == FAILED


def test_files_are_checked_after_the_probe_agents_stop(world):
    rows(world, references={"FIELD": ""})
    assert world.steps().index("credential-files") > world.steps().index("probe-stop")


def test_the_agents_environment_holds_the_tmux_servers_variables(monkeypatch):
    monkeypatch.setattr(box_probe, "run", lambda argv, *_, **__: (0, "TOKEN=from-tmux\n-REMOVED"))
    assert box_probe.agent_env()["TOKEN"] == "from-tmux"


def test_no_variable_leaves_the_box(monkeypatch):
    monkeypatch.setattr(box_probe, "agent_env", lambda: {**os.environ, "TOKEN": "s3cret-value"})
    monkeypatch.setattr(router, "list_all", lambda harness=None: [])
    assert "s3cret-value" not in json.dumps(box_probe.facts({}, "cloud"))


def git(folder, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=test", "-c", "protocol.file.allow=always", "-C",
                    str(folder), *args], check=True, capture_output=True)


@pytest.fixture
def nested(tmp_path):
    """app > lib > deep, with `deep` not fetched."""
    for name, child in (("deep", None), ("lib", "deep"), ("app", "lib")):
        (tmp_path / name).mkdir()
        git(tmp_path / name, "init", "-q")
        if child:
            git(tmp_path / name, "submodule", "add", "-q", str(tmp_path / child), child)
        git(tmp_path / name, "commit", "-q", "--allow-empty", "-m", name)
    return tmp_path / "app"


def test_a_nested_submodule_that_was_not_fetched_is_named(nested):
    assert box_probe.repository(str(nested))["wrong"] == ["lib/deep"]


def test_code_that_differs_has_another_digest(tmp_path):
    (tmp_path / "one_conv").mkdir()
    program = tmp_path / "one_conv" / "a.py"
    program.write_text("1\n")
    before = box_probe.code_digest(tmp_path)
    program.write_text("2\n")
    assert box_probe.code_digest(tmp_path) != before


def test_an_answer_in_a_transcript_gives_its_sender(tmp_path):
    line = {"message": {"content": envelope(stub.answer(WORD), LiveSession("claude", "peer"))}}
    (tmp_path / "t.jsonl").write_text(json.dumps(line) + "\n")
    assert box_probe.received(tmp_path / "t.jsonl", stub.answer(WORD)) == ["claude:peer"]


def test_an_answer_quoted_without_a_message_is_not_received(tmp_path):
    (tmp_path / "t.jsonl").write_text(json.dumps({"message": {"content": stub.answer(WORD)}}) + "\n")
    assert box_probe.received(tmp_path / "t.jsonl", stub.answer(WORD)) == []


def ingress(*outcomes) -> None:
    path = bridge.bridge_dir() / "ingress.db"
    bridge.Ingress(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany("INSERT INTO deliveries (delivery, outcome, claimed) VALUES (?, ?, 100)",
                       [(str(number), outcome) for number, outcome in enumerate(outcomes)])


@pytest.fixture
def managed(monkeypatch, tmp_path):
    unit = tmp_path / "unit"
    unit.touch()
    monkeypatch.setattr(box_probe.service, "path", lambda: unit)
    monkeypatch.setattr(box_probe, "managed_service", lambda: True)


def test_a_bridge_working_on_another_request_is_not_killed(managed):
    ingress(None, None)
    with pytest.raises(box_probe.CheckError):
        box_probe.kill_bridge(popen=lambda *_, **__: None)


def test_the_kill_waits_until_its_answer_has_left(managed):
    ingress(None, "accepted")
    commands = []
    box_probe.kill_bridge(popen=lambda argv, **_: commands.append(argv[-1]))
    assert f"time.sleep({box_probe.KILL_DELAY_SECONDS})" in commands[0]


def test_only_a_test_session_can_be_stopped():
    with pytest.raises(box_probe.CheckError):
        box_probe.stop_probe("claude:x", "claude-app")


@pytest.mark.parametrize("processes", ["12 1 pts/1 zsh", "4242 1 ? tmux: server\n12 4242 pts/1 bash"])
def test_a_terminal_outside_the_default_tmux_server_blocks_restart(monkeypatch, processes):
    monkeypatch.setattr(box_probe, "tmux_sessions", lambda: {})
    monkeypatch.setattr(router, "list_all", lambda: [])
    monkeypatch.setattr(box_probe, "run", lambda argv: (0, processes))
    assert box_probe.activity()["others"] == ["terminal pts/1"]


def test_an_unreadable_terminal_list_blocks_the_check(monkeypatch):
    monkeypatch.setattr(box_probe, "tmux_sessions", lambda: {})
    monkeypatch.setattr(box_probe, "run", lambda argv: (0, ""))
    with pytest.raises(box_probe.CheckError, match="terminal process list"):
        box_probe.activity()


def test_a_probe_pane_is_not_a_second_login(monkeypatch):
    monkeypatch.setattr(box_probe, "tmux_sessions", lambda: {"check-stub-1": "3537:$1:1"})
    probe = {"tmux": "check-stub-1", "id": "3537:$1:1"}
    monkeypatch.setattr(box_probe, "proofs", lambda: {"probes": {"claude:test": probe}})
    monkeypatch.setattr(router, "list_all", lambda: [])
    monkeypatch.setattr(box_probe, "run", lambda argv: (0, "3537 1 ? tmux: server\n9 3537 pts/1 bash"))
    assert box_probe.activity() == {"sessions": [], "others": [], "probes": ["claude:test"]}


def test_an_unregistered_tmux_session_with_a_probe_name_blocks_reboot(monkeypatch):
    monkeypatch.setattr(box_probe, "tmux_sessions", lambda: {"check-stub-1": "42:$1:1"})
    monkeypatch.setattr(router, "list_all", lambda: [])
    assert "tmux check-stub-1" in box_probe.activity()["others"]


def test_a_session_named_like_a_probe_blocks_reboot(monkeypatch):
    monkeypatch.setattr(router, "list_all", lambda: [LiveSession("codex", "work", title=stub.TITLE)])
    assert box_probe.activity()["sessions"] == ["codex:work"]


@contextmanager
def tmux_server(env):
    """Start the private server before a probe so daemon startup cannot hold the client's pipes."""
    with subprocess.Popen(["tmux", "-D", "-f", os.devnull], env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as service:
        try:
            deadline = time.monotonic() + 30
            socket = Path(env["TMUX_TMPDIR"]) / f"tmux-{os.getuid()}" / "default"
            while not socket.is_socket():
                if service.poll() is not None or time.monotonic() >= deadline:
                    pytest.fail("the private tmux server did not start")
                time.sleep(0.1)
            yield
        finally:
            service.terminate()
            try:
                service.wait(timeout=10)
            except subprocess.TimeoutExpired:
                service.kill()


def test_a_started_stub_is_listed_until_it_is_stopped(monkeypatch, tmp_path):
    monkeypatch.setenv("UV_CACHE_DIR", os.environ.get("UV_CACHE_DIR", str(Path.home() / ".cache/uv")))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("TMUX", raising=False)
    if spawn._tmux("-V").returncode:
        pytest.skip("tmux is not installed")
    launch = spawn.Launch
    env = {name: os.environ[name] for name in ("CLAUDE_CONFIG_DIR", "ONE_CONV_LIVE_DIR")}
    monkeypatch.setattr(spawn, "Launch", lambda argv, _: launch(argv, env))
    with tempfile.TemporaryDirectory(prefix="oc-tmux-") as sockets:
        monkeypatch.setenv("TMUX_TMPDIR", sockets)
        with tmux_server(os.environ):
            started = box_probe.start_stub()
            assert box_probe.stop_probe(started["address"], started["tmux"])["stopped"]


@pytest.mark.parametrize(("target", "peer"), [("unknown", "other"), ("cloud", "unknown"), ("mac", "other")])
def test_unregistered_boxes_and_the_caller_are_refused(repairable, tmp_path, target, peer):
    with pytest.raises(box_probe.CheckError):
        box_check.check(target, str(tmp_path), peer=peer, link=repairable)


def test_a_bridge_without_a_probe_registry_cannot_run_disruptive_steps(world):
    del world.facts["probes"]
    rows(world)
    assert "bridge-kill" not in world.steps()


def test_the_service_must_own_the_bridge(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".bashrc").write_text(box_probe.box_setup.BASHRC_MARK)
    monkeypatch.setattr(box_probe, "run", lambda argv: (0, "MainPID=1\nActiveState=active\nUnitFileState=enabled")
                        if argv[0] == "systemctl" else (0, "1"))
    assert not box_probe.managed_service()


def test_a_kill_requires_a_managed_service(monkeypatch):
    monkeypatch.setattr(box_probe, "managed_service", lambda: False)
    with pytest.raises(box_probe.CheckError):
        box_probe.kill_bridge(popen=lambda *_, **__: pytest.fail("unmanaged kill"))


def test_a_new_unit_needs_a_new_restart(world):
    world.facts["proofs"] = {box_check.REBOOT_ROW: proof(boot="prior", unit="old")}
    rows(world)
    assert "box-stop" in world.steps()


def test_a_caller_cannot_write_the_registry_as_proof():
    with pytest.raises(box_probe.CheckError):
        box_probe.on_box({"step": "proof-save", "row": "probes", "rows": {"probes": {}}}, "cloud", {})


def test_the_box_stamps_the_proof(monkeypatch):
    monkeypatch.setattr(box_probe, "bridge_facts", lambda node: bridge_facts())
    box_probe.on_box({"step": "proof-save", "row": box_check.KILL_ROW, "boot": "other"}, "cloud", {})
    assert box_probe.proofs()[box_check.KILL_ROW]["boot"] == "boot-1"


@pytest.mark.parametrize("step", ["probe-stop", "probe-ask", "probe-heard", "own-agent"])
def test_a_reused_tmux_name_never_authorizes_a_probe(monkeypatch, step):
    monkeypatch.setattr(box_probe, "tmux_sessions", lambda: {"probe": "42:$1:1"})
    box_probe.remember("claude:mine", "probe")
    monkeypatch.setattr(box_probe, "tmux_sessions", lambda: {"probe": "42:$2:1"})
    with pytest.raises(box_probe.CheckError):
        box_probe.on_box({"step": step, "address": "claude:mine", "tmux": "probe", "word": WORD,
                          "to": f"other/claude:{box_probe.stub_id()}"}, "cloud", {})


def test_a_concurrent_registration_cannot_discard_a_newer_probe(monkeypatch):
    sessions = {"first": "42:$1:1"}
    monkeypatch.setattr(box_probe, "tmux_sessions", lambda: sessions.copy())
    keep = box_probe._keep

    def interleave(update):
        sessions["second"] = "42:$2:1"
        monkeypatch.setattr(box_probe, "_keep", keep)
        box_probe.remember("claude:second", "second")
        return keep(update)

    monkeypatch.setattr(box_probe, "_keep", interleave)
    box_probe.remember("claude:first", "first")
    assert set(box_probe.proofs()["probes"]) == {"claude:first", "claude:second"}


def test_a_question_cannot_target_an_agent_at_work(monkeypatch):
    monkeypatch.setattr(box_probe, "own_agent", lambda address: {})
    with pytest.raises(box_probe.CheckError, match="random word"):
        box_probe.ask("claude:mine", "mac/claude:worker", WORD)


def test_arrival_after_initial_facts_prevents_stop(world):
    world.activities = [{"sessions": ["claude:busy"], "others": [], "probes": []}]
    rows(world)
    assert "box-stop" not in world.steps()


def test_a_second_check_waits_for_the_first_probe_to_finish(world):
    world.activities = [{"sessions": [], "others": [], "probes": ["claude:test"]}]
    rows(world)
    assert world.steps().count("activity") == 2


def test_reboot_rechecks_other_activity_after_the_last_probe_leaves(world):
    world.activities = [{"sessions": ["claude:ending"], "others": [], "probes": ["claude:test"]}]
    assert rows(world)[box_check.REBOOT_ROW].state == OK


def test_a_real_login_still_blocks_reboot_after_another_check(world):
    world.activities = [{"sessions": [], "others": ["login me"], "probes": ["claude:test"]}]
    world.facts["others"] = ["login me"]
    rows(world)
    assert "box-stop" not in world.steps()


def test_reboot_gives_up_on_an_overlapping_check_at_the_deadline(world):
    world.activities = [{"sessions": [], "others": [], "probes": ["claude:test"]}]
    clock = iter([0, box_check.RETURN_SECONDS])
    checker = box_check.Checker("cloud", world, world, clock=lambda: next(clock))
    assert checker.reboot(world.facts)[0].state == FAILED


def test_row_details_are_redacted():
    assert "canary" not in Row("git", FAILED, "password=canary").detail


def test_the_question_after_the_kill_must_come_from_the_caller(world):
    world.sender = "other/claude:someone"
    assert rows(world)[box_check.KILL_ROW].state == FAILED


def test_parallel_callers_have_distinct_registrations():
    first = box_check.CallerProbe("mac")
    try:
        second = box_check.CallerProbe("mac")
        try:
            assert {s.id for s in box_probe.claude.list_sessions()} == {first.session.id, second.session.id}
        finally:
            second.close()
    finally:
        first.close()


def test_only_configured_harnesses_count(repairable, tmp_path, monkeypatch):
    monkeypatch.setattr(box_check.box_create, "_git", lambda *_: COMMIT)
    repairable.facts.update(git=IDENTITY, logins={"claude": True})
    assert check(repairable, tmp_path)["verdict"] == "ready"


def test_an_explicit_harness_needs_its_own_login(world):
    world.facts["logins"] = {"claude": True}
    assert rows(world, harnesses=("codex",))["codex login"].state == FAILED


def test_no_configured_harness_is_a_failure(world):
    assert box_check.verdict(list(rows(world, harnesses=()).values())) == FAILED
