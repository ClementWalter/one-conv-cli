#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "pytest==9.1.1",
#     "pytest-xdist==3.8.0",
#     "click==8.3.3",
#     "curl_cffi==0.13.0",
#     "pycryptodome==3.23.0",
#     "mcp==2.2.0",
#     "websockets==17.2",
#     "numpy==2.5.4",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""`one-conv live check --on`: a change tested on whichever relay machine has room."""

import json
import os
import signal
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from one_conv.live import check, check_remote, code, expose, remote, router, slots, spawn, spawn_remote, transfer
from one_conv.live.check_remote import Room, choose
from one_conv.live.cli import build_live_group


@pytest.fixture
def work(tmp_path, monkeypatch):
    """A repository with an uncommitted file, as the current folder."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("ONE_CONV_CHECKOUTS", str(tmp_path / "checkouts"))
    monkeypatch.delenv(slots.INSIDE_ENV, raising=False)
    monkeypatch.setattr(router, "whoami", lambda *a, **kw: None)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@t")
    root = tmp_path / "project"
    root.mkdir()
    code.git(root, "init", "-b", "main")
    (root / "a.txt").write_text("a\n")
    code.git(root, "add", ".")
    code.git(root, "commit", "-m", "base")
    (root / "new.txt").write_text("new\n")
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def box(work, monkeypatch):
    """Another machine: the relay's requests and uploads loop back into its handlers, and tmux runs its job at once."""
    asked = []

    def call(node, kind, timeout=60, **fields):
        asked.append(kind)
        handler = code.handle if kind.startswith("code-") else check_remote.handle
        return json.loads(json.dumps(handler({"kind": kind, **fields}, "mac/user")))

    opened = []

    def begin(receiver, expire):
        opened.append(receiver)
        return "transfer"

    def upload(ident, file):
        file.seek(0)
        opened[-1].received[0] = opened[-1].file.write(file.read())

    monkeypatch.setattr(remote, "call", call)
    monkeypatch.setattr(expose, "relay", Mock)
    monkeypatch.setattr(transfer.Receiver, "begin", begin)
    monkeypatch.setattr(transfer, "upload", upload)
    monkeypatch.setattr(spawn, "start_detached", lambda name, argv: check_remote.run_job(argv[-1]))
    monkeypatch.setattr(spawn, "tmux_taken", lambda name: False)
    monkeypatch.setattr(spawn_remote, "own_node", lambda: "mac")
    monkeypatch.setattr(check_remote, "POLL_SECONDS", (0.0, 0.0))
    return asked


def on_box(*args):
    return CliRunner().invoke(build_live_group(["one-conv"]), ["check", "--on", "box", *args])


# --- which machine ---------------------------------------------------------------------------------

BUSY = "CPU 3% idle, needs 25%"


@pytest.mark.parametrize(("own", "others", "chosen"), [
    (Room(""), [Room("a")], ""),
    (Room("", BUSY), [Room("a")], "a"),
    (Room("", waiting=1), [Room("a")], "a"),
    (Room("", BUSY), [Room("a", missing=True)], ""),
    (Room("", missing=True), [Room("a", BUSY)], "a"),
    (Room("", missing=True), [], ""),
    (Room("", BUSY), [Room("a"), Room("b", known=True)], "b"),
    (Room("", BUSY), [Room("a", running=2), Room("b", running=1)], "b"),
    (Room("", BUSY, waiting=2), [Room("a", BUSY, waiting=1)], "a"),
    (Room("", BUSY, waiting=1), [Room("a", BUSY, waiting=1)], ""),
], ids=["room here", "busy here", "line here", "program missing there", "program missing here", "nowhere", "warm first",
        "least loaded", "shortest line", "equal lines stay here"])
def test_choice_of_the_machine(own, others, chosen):
    assert choose(own, others) == chosen


def test_a_machine_that_refuses_is_no_candidate(monkeypatch):
    monkeypatch.setattr(check_remote.hubclient, "configured", lambda: Mock(node="mac"))
    monkeypatch.setattr(check_remote.nodes, "listed", lambda hub: [{"node": "old", "online": True}])
    monkeypatch.setattr(remote, "call", Mock(side_effect=remote.Refused("unknown request")))
    assert check_remote.rooms() == []


def test_room_with_a_queue_elsewhere_is_read(monkeypatch):
    monkeypatch.setattr(check_remote.hubclient, "configured", lambda: Mock(node="mac"))
    monkeypatch.setattr(check_remote.nodes, "listed", lambda hub: [{"node": "box", "online": True}, {"node": "off"}, {"node": "mac", "online": True}])
    monkeypatch.setattr(remote, "call", lambda *a, **kw: {"lack": "", "running": 2, "waiting": 1, "later": 1})
    assert check_remote.rooms() == [Room("box", running=2, waiting=1)]


def test_any_with_room_here_asks_nobody(work, monkeypatch):
    monkeypatch.setattr(check_remote, "here", lambda argv=None: Room(""))
    monkeypatch.setattr(check_remote, "rooms", Mock(side_effect=AssertionError))
    assert check_remote.pick(check.repo_at(str(work)), ["true"]) == ""


# --- the check itself ------------------------------------------------------------------------------


def test_uncommitted_files_are_tested_there(box):
    assert on_box("--", "test", "-f", "new.txt").exit_code == 0


def test_the_command_does_not_run_in_the_callers_tree(box, work):
    on_box("--", "touch", "trace")
    assert not (work / "trace").exists()


def test_the_exit_code_comes_back(box):
    assert on_box("--", "sh", "-c", "exit 7").exit_code == 7


def test_the_end_of_a_failed_log_is_shown(box):
    assert "broken here" in on_box("--", "sh", "-c", "echo broken here; exit 1").output


def test_the_verdict_names_the_machine(box):
    assert " on box: true" in on_box("--", "true").output


def test_the_verdict_is_listed_here(box):
    on_box("--", "true")
    assert [row.node for row in check.recent() if row.node] == ["box"]


def test_the_log_can_be_read_here(box):
    result = json.loads(on_box("--json", "--", "echo", "hello").output.splitlines()[-1])
    assert Path(result["log"]).read_text() == "hello\n"


def test_files_that_passed_there_are_not_tested_again(box):
    on_box("--", "true")
    assert json.loads(on_box("--json", "--", "true").output.splitlines()[-1])["reused"]


def test_a_pass_there_does_not_answer_a_check_here(box, work):
    on_box("--", "true")
    repo = check.repo_at(str(work))
    assert check.passed_before(repo, check.from_working_tree(repo), ["true"]) is None


def test_a_folder_inside_the_repository_is_kept(box, work, monkeypatch):
    (work / "sub").mkdir()
    (work / "sub" / "here.txt").write_text("x")
    monkeypatch.chdir(work / "sub")
    assert on_box("--", "test", "-f", "here.txt").exit_code == 0


def test_a_program_missing_there_is_refused(box):
    assert "no-such-program is not installed there" in on_box("--", "no-such-program").output


def test_submodules_travel_with_the_change(box, work):
    child = work / "child"
    child.mkdir()
    code.git(child, "init")
    (child / "inner.txt").write_text("x")
    code.git(child, "add", ".")
    code.git(child, "commit", "-m", "inner")
    (work / ".gitmodules").write_text('[submodule "child"]\n path = child\n url = https://private.invalid/child\n')
    code.git(work, "add", ".")
    code.git(work, "commit", "-m", "link")
    assert on_box("--", "test", "-f", "child/inner.txt").exit_code == 0


def test_a_lost_job_is_said_to_be_lost(box, monkeypatch):
    monkeypatch.setattr(spawn, "start_detached", lambda name, argv: None)
    assert "ended on box without a verdict" in on_box("--", "true").output


def test_an_interrupted_wait_stops_the_job_there(box, monkeypatch):
    monkeypatch.setattr(spawn, "start_detached", lambda name, argv: None)
    monkeypatch.setattr(check_remote, "_wait", Mock(side_effect=KeyboardInterrupt))
    monkeypatch.setattr(spawn, "_tmux", Mock())
    on_box("--", "true")
    assert box[-1] == "check-stop"


def test_a_repeated_signal_does_not_cut_the_stop_short(box, monkeypatch):
    monkeypatch.setattr(spawn, "start_detached", lambda name, argv: None)
    monkeypatch.setattr(check_remote, "_wait", lambda *args: os.kill(os.getpid(), signal.SIGTERM))
    stopped = []

    def stop(*args):
        os.kill(os.getpid(), signal.SIGTERM)
        stopped.append(args)

    monkeypatch.setattr(spawn, "_tmux", stop)
    on_box("--", "true")
    assert len(stopped) == 1


def test_an_interrupt_before_the_start_is_confirmed_stops_the_job(box, monkeypatch):
    def killed(name, argv):
        raise KeyboardInterrupt
    monkeypatch.setattr(spawn, "start_detached", killed)
    monkeypatch.setattr(spawn, "_tmux", Mock())
    on_box("--", "true")
    assert box[-1] == "check-stop"


def test_a_start_that_arrives_after_its_stop_is_refused(box):
    on_box("--", "true")
    check_remote.handle({"kind": "check-stop", "job": "a" * 12}, "mac/user")
    commit = code.git(Path.cwd(), "rev-parse", "HEAD")
    with pytest.raises(remote.Refused, match="stopped"):
        check_remote.handle({"kind": "check-start", "name": "project", "commit": commit, "base": commit, "argv": ["true"],
                             "job": "a" * 12}, "mac/user")


def test_a_finished_job_is_not_stopped(box):
    on_box("--", "true")
    assert "check-stop" not in box


def test_a_short_cut_of_the_relay_is_waited_out(monkeypatch):
    answers = iter([remote.Unreachable("cut"), {"state": "running"}, {"state": "done", "result": {}}])
    monkeypatch.setattr(remote, "call", Mock(side_effect=answers))
    assert check_remote._wait("box", "0" * 12, print, lambda seconds: None)["state"] == "done"


def test_a_long_cut_ends_the_wait(monkeypatch):
    monkeypatch.setattr(check_remote, "LOST_SECONDS", -1)
    monkeypatch.setattr(remote, "call", Mock(side_effect=remote.Unreachable("cut")))
    with pytest.raises(remote.Unreachable, match="run the same command again"):
        check_remote._wait("box", "0" * 12, print, lambda seconds: None)


def test_waiting_there_is_said_once(monkeypatch):
    waiting = {"state": "waiting", "why": "others are ahead, 2 ahead"}
    monkeypatch.setattr(remote, "call", Mock(side_effect=[waiting, waiting, {"state": "done"}]))
    said = []
    check_remote._wait("box", "0" * 12, said.append, lambda seconds: None)
    assert said == ["waiting on box: others are ahead, 2 ahead"]


# --- what the machine that runs it accepts ----------------------------------------------------------


@pytest.mark.parametrize("change", [{"argv": []}, {"argv": "rm"}, {"commit": "HEAD"}, {"base": "--all"}, {"subdir": "../.."},
                                    {"subdir": "/etc"}, {"name": "never-sent"}, {"name": "../x"}, {"job": "../x"}])
def test_a_malformed_request_is_refused(box, change):
    on_box("--", "true")
    request = {"kind": "check-start", "name": "project", "commit": "a" * 40, "base": "a" * 40, "argv": ["true"],
               "job": "a" * 12, **change}
    with pytest.raises(remote.Refused):
        check_remote.handle(request, "mac/user")


@pytest.mark.parametrize("job", ["../../x", "", "0" * 12])
def test_an_unknown_job_is_refused(box, job):
    with pytest.raises(remote.Refused):
        check_remote.handle({"kind": "check-status", "job": job}, "mac/user")


def test_a_log_full_of_control_characters_fits_the_answer(tmp_path):
    (tmp_path / "log").write_text("\x1b" * 200_000)
    assert len(json.dumps(check_remote._tail(str(tmp_path / "log")))) <= check_remote.TAIL_CHARS + 2


def test_old_jobs_are_forgotten(box, monkeypatch):
    on_box("--", "true")
    monkeypatch.setattr(check, "KEEP_SECONDS", -1)
    on_box("--again", "--", "true")
    assert len(list(check_remote._jobs().glob("*.json"))) == 1


def test_a_machine_whose_queue_works_stays_on(monkeypatch):
    monkeypatch.setattr(slots, "tickets", lambda: [slots.Ticket("x", "/", "me", 0)])
    assert spawn_remote.active_ago() == 0


def test_all_queues_are_shown(monkeypatch):
    monkeypatch.setattr(check_remote, "rooms", lambda: [Room("box", BUSY, 1, queue=({"label": "make", "by": "x", "queued": 1, "started": 1},))])
    assert f"box: 1 running, 0 waiting; no room for more: {BUSY}" in CliRunner().invoke(build_live_group(["one-conv"]), ["checks", "--all"]).output
