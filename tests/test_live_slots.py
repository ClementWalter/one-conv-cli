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
"""The machine-wide queue for heavy commands, with real processes: load, turns, signals and crashes."""

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from one_conv.live import machine, slots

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
def no_room(monkeypatch):
    """A machine that never has room for a second command."""
    monkeypatch.setenv("ONE_CONV_QUEUE_MIN_CPU", "101")
    monkeypatch.setenv("ONE_CONV_QUEUE_MIN_MEMORY", "0")
    monkeypatch.setenv("ONE_CONV_QUEUE_EVERY", "0")
    monkeypatch.delenv(slots.INSIDE_ENV, raising=False)


@pytest.fixture
def room(no_room, monkeypatch):
    """A machine that always has room."""
    monkeypatch.setenv("ONE_CONV_QUEUE_MIN_CPU", "0")


@pytest.fixture
def start(no_room):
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


NEED = slots.Limits(every=10, cpu=25, memory=20)


def rows(*started, alone=()):
    """Tickets by age, each with its start time (0 while it waits)."""
    return {Path(str(number)): slots.Ticket("x", "/", "me", 1.0, number in alone, start) for number, start in enumerate(started)}


@pytest.mark.parametrize("tickets, now, lack, expected", [
    pytest.param(rows(0), 100, "busy", "", id="an empty queue starts whatever the load"),
    pytest.param(rows(50, 0), 100, "", "", id="room beside a running one"),
    pytest.param(rows(*[50] * 20, 0), 100, "", "", id="no fixed number at once"),
    pytest.param(rows(50, 0), 100, "busy", "busy", id="no room"),
    pytest.param(rows(50, 95, 0), 100, "", "the last command is still ramping up", id="ramp-up"),
    pytest.param(rows(50, 0, 0), 100, "", "others are ahead", id="not its turn"),
    pytest.param(rows(50, 0, alone={0}), 100, "", "one of them needs the machine alone", id="one runs alone"),
    pytest.param(rows(50, 0, alone={1}), 100, "", "one of them needs the machine alone", id="wants to run alone"),
])
def test_blocker(tickets, now, lack, expected):
    assert slots.blocker(list(tickets)[-1], tickets, now, NEED, lack) == expected


@pytest.mark.parametrize("idle, memory, expected", [
    (25, 20, ""),
    (24, 90, "CPU 24% idle, needs 25%"),
    (90, 19, "memory 19% free, needs 20%"),
    (None, 90, slots.MEASURING),
    (90, None, slots.MEASURING),
])
def test_shortage(idle, memory, expected):
    assert slots.shortage(idle, memory, NEED) == expected


def test_limits_can_be_set(monkeypatch):
    monkeypatch.setenv("ONE_CONV_QUEUE_EVERY", "3")
    assert slots.limits().every == 3


def test_unreadable_limit_keeps_the_default(monkeypatch):
    monkeypatch.setenv("ONE_CONV_QUEUE_EVERY", "soon")
    assert slots.limits().every == 10


def test_idle_percent():
    assert machine.idle_percent((100, 100, 0), (130, 160, 10)) == 30


def test_idle_percent_survives_a_counter_that_wraps():
    assert machine.idle_percent((2 ** 32 - 10, 0), (20, 70)) == 30


def test_kernel_counts_cpu_time():
    before = machine.cpu_ticks()
    time.sleep(0.3)
    assert sum(machine.cpu_ticks()) > sum(before)


def test_kernel_reports_free_memory():
    assert 0 < machine.memory_free_percent() <= 100


def test_meter_waits_for_a_whole_window():
    assert machine.Meter().idle() is None


def test_meter_reads_the_last_window_only(monkeypatch):
    clock = iter([0, 3, 6])
    ticks = iter([(0, 0), (300, 0), (300, 300)])
    monkeypatch.setattr(machine.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(machine, "cpu_ticks", lambda: next(ticks))
    meter = machine.Meter()
    assert [meter.idle() for _ in range(3)] == [None, 100, 0]


def test_ticket_of_another_version_still_counts(no_room):
    folder = slots.queue_dir()
    folder.mkdir(parents=True)
    path = folder / f"{1:020d}-1.ticket"
    path.write_text(json.dumps({**vars(slots.Ticket("old", "/", "me", 1.0, started=2.0)), "lane": 1}))
    with path.open() as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert [ticket.running for ticket in slots.tickets()] == [True]


def test_job_counts_are_left_to_the_tools(start, monkeypatch):
    monkeypatch.delenv("CARGO_BUILD_JOBS", raising=False)
    assert start("--", "sh", "-c", "echo ${CARGO_BUILD_JOBS-none}").communicate(timeout=30)[0] == "none\n"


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
    assert [ticket.running for ticket in slots.tickets()] == [True, False]


def test_waiting_command_names_who_is_ahead(running, start):
    waiting = start("--", "true")
    waiting.stderr.readline()
    assert "running" in waiting.stderr.readline()


def test_commands_run_side_by_side_while_there_is_room(room, running, start):
    start("--", "sleep", "30")
    start("--", "sleep", "30")
    until(lambda: [ticket.running for ticket in slots.tickets()] == [True] * 3)
    assert [ticket.running for ticket in slots.tickets()] == [True] * 3


def test_alone_waits_for_an_empty_queue(room, running, start):
    start("--alone", "--", "true")
    until(lambda: len(slots.tickets()) == 2)
    time.sleep(machine.WINDOW_SECONDS + 1.5)
    assert [ticket.running for ticket in slots.tickets()] == [True, False]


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


def test_unrelated_process_with_a_reused_pid_survives(no_room):
    bystander = subprocess.Popen(["sleep", "30"], start_new_session=True)
    folder = slots.queue_dir()
    folder.mkdir(parents=True)
    ticket = slots.Ticket("old", "/", "user", 1.0, started=1.0, child=bystander.pid, child_born="Thu Jan  1 00:00:00 1970")
    (folder / f"{1:020d}-1.ticket").write_text(json.dumps(vars(ticket)))
    slots.tickets()
    survived = bystander.poll() is None
    os.killpg(bystander.pid, signal.SIGKILL)
    bystander.wait()
    assert survived
