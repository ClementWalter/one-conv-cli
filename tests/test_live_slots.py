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
"""The machine-wide queue for heavy commands, with real processes: turns, cores, signals and crashes."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from one_conv.live import slots

ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, str(ROOT / "one_conv_cli.py"), "live"]


def until(condition, seconds=20):
    """Waits for `condition()`; the caller's assertion reports what it ended on."""
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.05)
    return condition()


def alive(pid: int) -> bool:
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False).stdout
    return bool(state.strip()) and not state.startswith("Z")


@pytest.fixture
def one_slot(monkeypatch):
    monkeypatch.setenv(slots.SLOTS_ENV, "1")
    monkeypatch.delenv(slots.INSIDE_ENV, raising=False)


@pytest.fixture
def start(one_slot):
    """Starts `one-conv live run` in the background; stops what is left at the end."""
    started = []

    def run(*args, **kwargs):
        started.append(subprocess.Popen([*CLI, "run", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                        **kwargs))
        return started[-1]
    yield run
    for process in started:
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=20)


@pytest.fixture
def running(start, tmp_path):
    """A `live run` whose command wrote its pid and now sleeps; returns (runner, pid)."""
    mark = tmp_path / "pid"
    runner = start("--", "sh", "-c", f"echo $$ > {mark}.tmp; mv {mark}.tmp {mark}; exec sleep 60")
    until(mark.exists)
    until(lambda: any(ticket.child for ticket in slots.tickets()))
    return runner, int(mark.read_text())


def test_slot_count_follows_the_cores(monkeypatch):
    monkeypatch.delenv(slots.SLOTS_ENV, raising=False)
    monkeypatch.setattr(slots, "cores", lambda: 12)
    assert slots.slot_count() == 2


def test_small_machine_has_one_slot(monkeypatch):
    monkeypatch.delenv(slots.SLOTS_ENV, raising=False)
    monkeypatch.setattr(slots, "cores", lambda: 4)
    assert slots.slot_count() == 1


def test_slot_count_override(monkeypatch):
    monkeypatch.setenv(slots.SLOTS_ENV, "5")
    assert slots.slot_count() == 5


def test_share_splits_the_cores(monkeypatch):
    monkeypatch.setenv(slots.SLOTS_ENV, "2")
    monkeypatch.setattr(slots, "cores", lambda: 12)
    assert slots.share({})["CARGO_BUILD_JOBS"] == "6"


def test_share_keeps_the_callers_count():
    assert slots.share({"CARGO_BUILD_JOBS": "3"})["CARGO_BUILD_JOBS"] == "3"


def test_share_alone_gives_every_core(monkeypatch):
    monkeypatch.setattr(slots, "cores", lambda: 12)
    assert slots.share({}, alone=True)["CARGO_BUILD_JOBS"] == "12"


def test_run_returns_the_commands_exit_code(start):
    assert start("--", "sh", "-c", "exit 7").wait(timeout=30) == 7


def test_run_passes_output_through(start):
    assert start("--", "echo", "hello").communicate(timeout=30)[0] == "hello\n"


def test_run_refuses_an_unknown_command(start):
    assert "command not found" in start("--", "no-such-tool").communicate(timeout=30)[1]


def test_nested_run_does_not_wait_for_itself(start):
    assert start("--", *CLI, "run", "--", "echo", "inner").communicate(timeout=30)[0] == "inner\n"


def test_second_command_waits(running, start):
    start("--", "true")
    until(lambda: len(slots.tickets()) == 2)
    assert [ticket.lane for ticket in slots.tickets()] == [0, None]


def test_waiting_command_names_who_is_ahead(running, start):
    waiting = start("--", "true")
    waiting.stderr.readline()
    assert "running" in waiting.stderr.readline()


def test_two_slots_run_side_by_side(monkeypatch, running, start):
    monkeypatch.setenv(slots.SLOTS_ENV, "2")
    start("--", "sleep", "30")
    until(lambda: [ticket.lane for ticket in slots.tickets()] == [0, 1])
    assert [ticket.lane for ticket in slots.tickets()] == [0, 1]


def test_alone_waits_for_an_empty_machine(monkeypatch, running, start):
    monkeypatch.setenv(slots.SLOTS_ENV, "2")
    start("--alone", "--", "true")
    until(lambda: len(slots.tickets()) == 2)
    time.sleep(1.5)
    assert [ticket.lane for ticket in slots.tickets()] == [0, None]


def test_commands_run_in_the_order_they_came(running, start, tmp_path):
    order = tmp_path / "order"
    waiting = []
    for number in range(3):
        waiting.append(start("--", "sh", "-c", f"echo {number} >> {order}"))
        until(lambda count=number + 2: len(slots.tickets()) == count)
    running[0].terminate()
    for process in waiting:
        process.wait(timeout=30)
    assert order.read_text().split() == ["0", "1", "2"]


def test_stopping_the_runner_stops_the_command(running):
    runner, pid = running
    runner.terminate()
    runner.wait(timeout=20)
    until(lambda: not alive(pid))
    assert not alive(pid)


def test_stopped_runner_exits_with_the_signal(running):
    running[0].terminate()
    assert running[0].wait(timeout=20) == 128 + signal.SIGTERM


def test_killed_runner_frees_its_slot(running, start):
    running[0].kill()
    assert start("--", "true").wait(timeout=30) == 0


def test_command_of_a_killed_runner_is_stopped(running):
    runner, pid = running
    runner.kill()
    runner.wait(timeout=20)
    slots.tickets()
    until(lambda: not alive(pid))
    assert not alive(pid)


def test_unrelated_process_with_a_reused_pid_survives(one_slot):
    bystander = subprocess.Popen(["sleep", "30"], start_new_session=True)
    folder = slots.queue_dir()
    folder.mkdir(parents=True)
    ticket = slots.Ticket("old", "/", "user", 1.0, lane=0, child=bystander.pid, child_born="Thu Jan  1 00:00:00 1970")
    (folder / f"{1:020d}-1.ticket").write_text(json.dumps(vars(ticket)))
    slots.tickets()
    survived = bystander.poll() is None
    os.killpg(bystander.pid, signal.SIGKILL)
    bystander.wait()
    assert survived
