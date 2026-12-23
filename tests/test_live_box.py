"""Cloud boxes: the registry, Scaleway power calls, the idle keeper and teleport's wake-up."""

import json
import subprocess
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from one_conv.live import box, teleport
from one_conv.live.cli import build_live_group
from one_conv.live.inventory import Inventory
from one_conv.live.model import LiveSession

CLOUD = box.Box(node="cloud", provider="scaleway", server="srv-1", zone="fr-par-1")


@pytest.fixture
def scw():
    """A stub `scw` run: answers `server get` with the current state and records every call."""
    vm = SimpleNamespace(state="stopped", calls=[])

    def run(argv, **_):
        vm.calls.append(argv[1:4])
        if argv[3] == "start":
            vm.state = "running"
        elif argv[3] == "stop":
            vm.state = "stopped"
        return subprocess.CompletedProcess(argv, 0, json.dumps({"state": vm.state}), "")
    vm.run = run
    return vm


def test_a_registered_box_is_loaded_back():
    box.save({"cloud": CLOUD})
    assert box.load() == {"cloud": CLOUD}


def test_no_registry_means_no_boxes():
    assert box.load() == {}


def test_start_powers_on_a_stopped_box(scw):
    box.start(CLOUD, run=scw.run)
    assert scw.state == "running"


def test_start_passes_the_zone_and_waits(scw):
    box.start(CLOUD, run=scw.run)
    assert scw.calls[-1] == ["instance", "server", "start"]


def test_start_leaves_a_running_box_alone(scw):
    scw.state = "running"
    assert box.start(CLOUD, run=scw.run) is False


def test_stop_powers_off_a_running_box(scw):
    scw.state = "running"
    box.stop(CLOUD, run=scw.run)
    assert scw.state == "stopped"


def test_stop_leaves_a_stopped_box_alone(scw):
    assert box.stop(CLOUD, run=scw.run) is False


def test_a_failing_scw_names_the_command():
    def run(argv, **_):
        return subprocess.CompletedProcess(argv, 1, "", "permission denied")
    with pytest.raises(box.BoxError, match="permission denied"):
        box.state(CLOUD, run=run)


def test_a_box_first_seen_is_not_idle():
    assert box.idle_boxes({"cloud": CLOUD}, [], {}, now=1000.0, idle_seconds=60) == []


def test_a_box_without_busy_sessions_for_the_idle_time_is_idle():
    assert box.idle_boxes({"cloud": CLOUD}, [], {"cloud": 900.0}, now=1000.0, idle_seconds=60) == ["cloud"]


def test_a_busy_session_keeps_its_box_awake():
    sessions = [{"node": "cloud", "status": "busy", "online": True}]
    assert box.idle_boxes({"cloud": CLOUD}, sessions, {"cloud": 0.0}, now=1000.0, idle_seconds=60) == []


def test_an_idle_session_does_not_keep_its_box_awake():
    sessions = [{"node": "cloud", "status": "idle", "online": True}]
    assert box.idle_boxes({"cloud": CLOUD}, sessions, {"cloud": 0.0}, now=1000.0, idle_seconds=60) == ["cloud"]


def test_a_busy_session_elsewhere_does_not_keep_a_box_awake():
    sessions = [{"node": "mac", "status": "busy", "online": True}]
    assert box.idle_boxes({"cloud": CLOUD}, sessions, {"cloud": 0.0}, now=1000.0, idle_seconds=60) == ["cloud"]


def test_zero_idle_minutes_never_powers_off():
    assert box.idle_boxes({"cloud": CLOUD}, [], {"cloud": 0.0}, now=1000.0, idle_seconds=0) == []


def keeper_with(sessions, clock, logins=()):
    stopped = []
    keeper = box.Keeper(idle_seconds=60, check_seconds=10, clock=lambda: clock[0],
                        stopper=lambda item: stopped.append(item.node) or True, logins=lambda item: list(logins))
    client = SimpleNamespace(request=lambda method, path: {"sessions": sessions})
    return keeper, client, stopped


def test_the_keeper_powers_off_a_box_idle_since_its_first_look():
    box.save({"cloud": CLOUD})
    clock = [1000.0]
    keeper, client, stopped = keeper_with([], clock)
    keeper.poll(client)
    clock[0] = 1061.0
    keeper.poll(client)
    keeper.worker.join(timeout=5)
    assert stopped == ["cloud"]


def test_the_keeper_does_nothing_without_boxes():
    keeper, client, stopped = keeper_with([], [1000.0])
    assert keeper.poll(client) == []


def test_the_keeper_checks_at_most_every_check_interval():
    box.save({"cloud": CLOUD})
    clock = [1000.0]
    keeper, client, stopped = keeper_with([], clock)
    keeper.last_busy["cloud"] = 0.0
    keeper.poll(client)
    keeper.worker.join(timeout=5)
    clock[0] = 1005.0
    assert keeper.poll(client) == []


def test_box_add_registers_the_vm(monkeypatch):
    monkeypatch.setattr(box, "state", lambda item, run=None: "running")
    CliRunner().invoke(build_live_group(["one-conv"]), ["box", "add", "cloud", "--scaleway", "srv-1", "--yes"])
    assert box.load()["cloud"].server == "srv-1"


def test_box_add_without_yes_registers_nothing():
    CliRunner().invoke(build_live_group(["one-conv"]), ["box", "add", "cloud", "--scaleway", "srv-1"])
    assert box.load() == {}


def test_box_start_refuses_an_unknown_node():
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["box", "start", "nowhere", "--yes"])
    assert "not a registered box" in result.output


SENDER = LiveSession("claude", "c1")


def test_a_probe_is_asked_again_while_the_box_boots(monkeypatch):
    answers = [teleport.NoAnswer("box did not answer"), {"rows": [], "dir": "/srv", "platform": "linux"}]

    def ask(hub, node, sender, request, timeout, **_):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(teleport, "ask", ask)
    hub = SimpleNamespace(node="mac")
    report = teleport.run("cloud", SENDER, {}, Inventory(harness="claude", cwd="/w"), check_only=True, hub=hub,
                          probe_attempts=2)
    assert report["status"] == "checked"


def test_a_probe_without_retries_fails_on_the_first_silence(monkeypatch):
    def ask(hub, node, sender, request, timeout, **_):
        raise teleport.NoAnswer("box did not answer")
    monkeypatch.setattr(teleport, "ask", ask)
    with pytest.raises(teleport.NoAnswer):
        teleport.run("cloud", SENDER, {}, Inventory(harness="claude", cwd="/w"), check_only=True,
                     hub=SimpleNamespace(node="mac"))


def test_the_keeper_keeps_a_box_someone_is_logged_in_to():
    box.save({"cloud": CLOUD})
    clock = [1000.0]
    keeper, client, stopped = keeper_with([], clock, logins=["me pts/0 2026-11-30 14:10 (1.2.3.4)"])
    keeper.last_busy["cloud"] = 0.0
    keeper.poll(client)
    keeper.worker.join(timeout=5)
    assert stopped == []


def ssh_run(who="", returncode=0, ips=({"address": "1.2.3.4"},)):
    """A stub run answering `scw instance server get` with public IPs and `ssh ... who` with `who`; records argv."""
    calls = []

    def run(argv, **_):
        calls.append(argv)
        if argv[0] == "scw":
            return subprocess.CompletedProcess(argv, 0, json.dumps({"state": "running", "public_ips": list(ips)}), "")
        return subprocess.CompletedProcess(argv, returncode, who, "")
    run.calls = calls
    return run


def test_ssh_logins_lists_who_lines():
    assert box.ssh_logins(CLOUD, run=ssh_run("me pts/0 2026-11-30 14:10 (1.2.3.4)\n")) == ["me pts/0 2026-11-30 14:10 (1.2.3.4)"]


@pytest.mark.parametrize("process", ["10 1 pts/0 zsh", "10 1 pts/0 tmux: client"])
def test_a_coder_terminal_counts_even_without_a_login_record(process):
    item = box.Box("work", "coder", "work", "")
    assert box.ssh_logins(item, run=ssh_run(f"1 0 ? systemd\n{process}")) == ["pts/0"]


def test_a_parked_tmux_pane_does_not_keep_a_coder_box_on():
    processes = "10 1 ? tmux: server\n20 10 pts/0 bash\n30 20 pts/0 sleep"
    assert box.ssh_logins(box.Box("work", "coder", "work", ""), run=ssh_run(processes)) == []


def test_an_orphan_in_a_tmux_pane_does_not_hide_a_separate_login():
    processes = "10 1 ? tmux: server\n20 10 pts/0 bash\n30 1 pts/0 sleep\n40 1 pts/1 zsh"
    assert box.coder_terminals(processes, {10}) == ["pts/1"]


@pytest.mark.parametrize("output", ["", "not a process", "x 12 pts/2 zsh"])
def test_unreadable_processes_are_not_an_empty_box(output):
    with pytest.raises(box.BoxError, match="terminal process list"):
        box.ssh_logins(box.Box("work", "coder", "work", ""), run=ssh_run(output))


def test_ssh_logins_empty_when_ssh_fails():
    assert box.ssh_logins(CLOUD, run=ssh_run("x\n", returncode=255)) == []


def test_ssh_logins_empty_without_public_ip():
    assert box.ssh_logins(CLOUD, run=ssh_run("x\n", ips=())) == []


def test_ssh_logins_uses_the_registered_user():
    run = ssh_run()
    box.ssh_logins(box.Box(node="cloud", provider="scaleway", server="srv-1", zone="fr-par-1", user="ops"), run=run)
    assert "ops@1.2.3.4" in run.calls[-1]


def test_ssh_logins_defaults_to_this_machines_user(monkeypatch):
    monkeypatch.setattr(box.getpass, "getuser", lambda: "me")
    run = ssh_run()
    box.ssh_logins(CLOUD, run=run)
    assert "me@1.2.3.4" in run.calls[-1]


def test_a_registry_entry_without_user_loads():
    box.registry_path().parent.mkdir(parents=True, exist_ok=True)
    box.registry_path().write_text(json.dumps({"cloud": {"node": "cloud", "provider": "scaleway", "server": "srv-1", "zone": "fr-par-1"}}))
    assert box.load()["cloud"].user == ""


def test_box_add_records_the_user(monkeypatch):
    monkeypatch.setattr(box, "state", lambda item, run=None: "running")
    CliRunner().invoke(build_live_group(["one-conv"]), ["box", "add", "cloud", "--scaleway", "srv-1", "--user", "ops", "--yes"])
    assert box.load()["cloud"].user == "ops"


def test_ssh_command_logs_in_as_the_box_user():
    assert box.ssh_command(box.Box("cloud", "scaleway", "srv-1", "fr-par-1", user="ops"), "1.2.3.4") == ["ssh", "-t", "ops@1.2.3.4"]


def test_ssh_command_passes_the_remote_command_words():
    item = box.Box("cloud", "scaleway", "srv-1", "fr-par-1", user="ops")
    assert box.ssh_command(item, "1.2.3.4", ("wa", "login"))[-1] == "wa login"


class Port:
    def close(self):
        pass


def test_wait_ssh_returns_once_the_port_answers():
    answers = iter([OSError("refused"), OSError("refused"), Port()])

    def connect(address, timeout):
        answer = next(answers)
        if isinstance(answer, OSError):
            raise answer
        return answer
    assert box.wait_ssh("1.2.3.4", connect=connect, sleep=lambda seconds: None) is True


def test_wait_ssh_gives_up_after_the_timeout():
    clock = iter([0.0, 10.0, 200.0])

    def refuse(address, timeout):
        raise OSError("refused")
    assert box.wait_ssh("1.2.3.4", timeout=180, connect=refuse, clock=lambda: next(clock), sleep=lambda s: None) is False


@pytest.fixture
def ssh_session(monkeypatch):
    """`live box ssh` with the VM, its IP and the ssh port stubbed; records start calls and the exec'd argv."""
    calls = SimpleNamespace(started=[], argv=None, state="stopped")
    box.save({"cloud": box.Box("cloud", "scaleway", "srv-1", "fr-par-1", user="ops")})
    monkeypatch.setattr(box, "state", lambda item, run=None: calls.state)
    monkeypatch.setattr(box, "start", lambda item, run=None: calls.started.append(item.node) or True)
    monkeypatch.setattr(box, "address", lambda item, run=None: "1.2.3.4")
    monkeypatch.setattr(box, "wait_ssh", lambda host: True)
    monkeypatch.setattr("os.execvp", lambda file, argv: setattr(calls, "argv", argv))
    return calls


def test_box_ssh_powers_on_a_stopped_box(ssh_session):
    CliRunner().invoke(build_live_group(["one-conv"]), ["box", "ssh", "cloud"])
    assert ssh_session.started == ["cloud"]


def test_box_ssh_leaves_a_running_box_alone(ssh_session):
    ssh_session.state = "running"
    CliRunner().invoke(build_live_group(["one-conv"]), ["box", "ssh", "cloud"])
    assert ssh_session.started == []


def test_box_ssh_runs_the_command_after_dashes(ssh_session):
    CliRunner().invoke(build_live_group(["one-conv"]), ["box", "ssh", "cloud", "--", "wa", "login"])
    assert ssh_session.argv == ["ssh", "-t", "ops@1.2.3.4", "wa login"]


def test_box_ssh_refuses_an_unknown_node():
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["box", "ssh", "nope"])
    assert "not a registered box" in result.output


def test_ssh_command_keeps_a_one_string_command_a_shell_line():
    item = box.Box("cloud", "scaleway", "srv-1", "fr-par-1", user="ops")
    assert box.ssh_command(item, "1.2.3.4", ("atuin sync; atuin status",))[-1] == "atuin sync; atuin status"


def test_delete_powers_off_a_running_box_first(scw):
    scw.state = "running"
    box.delete(CLOUD, run=scw.run)
    assert scw.calls[-2] == ["instance", "server", "stop"]


def test_delete_removes_the_vm(scw):
    box.delete(CLOUD, run=scw.run)
    assert scw.calls[-1] == ["instance", "server", "delete"]


def test_delete_takes_the_ips_and_volumes_along():
    argvs = []

    def run(argv, **_):
        argvs.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"state": "stopped"}), "")
    box.delete(CLOUD, run=run)
    assert argvs[-1][4:] == ["srv-1", "zone=fr-par-1", "with-ip=true", "with-volumes=all", "-o", "json"]


def test_box_rm_unregisters_the_box():
    box.save({"cloud": CLOUD})
    CliRunner().invoke(build_live_group(["one-conv"]), ["box", "rm", "cloud", "--yes"])
    assert box.load() == {}


def test_box_rm_without_delete_vm_leaves_the_vm(monkeypatch):
    box.save({"cloud": CLOUD})
    deleted = []
    monkeypatch.setattr(box, "delete", lambda item, run=None: deleted.append(item.node))
    CliRunner().invoke(build_live_group(["one-conv"]), ["box", "rm", "cloud", "--yes"])
    assert deleted == []


def test_box_rm_delete_vm_deletes_the_vm(monkeypatch):
    box.save({"cloud": CLOUD})
    deleted = []
    monkeypatch.setattr(box, "delete", lambda item, run=None: deleted.append(item.node))
    CliRunner().invoke(build_live_group(["one-conv"]), ["box", "rm", "cloud", "--delete-vm", "--yes"])
    assert deleted == ["cloud"]


def test_box_rm_keeps_the_box_when_the_delete_fails(monkeypatch):
    box.save({"cloud": CLOUD})

    def fail(item, run=None):
        raise box.BoxError("scw instance server failed")
    monkeypatch.setattr(box, "delete", fail)
    CliRunner().invoke(build_live_group(["one-conv"]), ["box", "rm", "cloud", "--delete-vm", "--yes"])
    assert "cloud" in box.load()


def test_box_rm_without_yes_keeps_the_box():
    box.save({"cloud": CLOUD})
    CliRunner().invoke(build_live_group(["one-conv"]), ["box", "rm", "cloud"])
    assert "cloud" in box.load()


def test_box_rm_refuses_an_unknown_node():
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["box", "rm", "nowhere", "--yes"])
    assert "not a registered box" in result.output
