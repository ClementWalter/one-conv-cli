"""`live box create`: renting Coder workspaces, resuming a broken setup, and doing both for another node."""

import contextlib
import dataclasses
import json
import os
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from one_conv.live import box, box_create, box_setup, hubclient, remote
from one_conv.live.cli import build_live_group

REFERENCE = "op://Work/codex/token"
CREATED = box.Box(node="review-1", provider="coder", server="me/review-1", zone="", by="laptop")
OLD_FIELDS = {"node", "provider", "server", "zone", "user"}


def done(stdout="", code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


@pytest.fixture
def coder(monkeypatch):
    """A stub `coder` that keeps its workspaces in `vms`; `calls` are its arguments."""
    seen = SimpleNamespace(vms={}, calls=[], fails=False)
    monkeypatch.setattr(box_create, "relay", lambda: None)
    monkeypatch.setattr(box_create.nodes, "listed", lambda client: [])

    def run(argv, **_):
        seen.calls.append(argv[1:])
        if argv[1] == "list":
            rows = [{"owner_name": "me", "name": name, "latest_build": {"status": state}} for name, state in seen.vms.items()]
            return done(json.dumps(rows))
        if argv[1] == "create":
            seen.vms[argv[2]] = "failed" if seen.fails else "running"
            return done(code=1 if seen.fails else 0, stderr="quota exceeded" if seen.fails else "")
        return done()
    seen.run = run
    return seen


@pytest.fixture
def steps(monkeypatch):
    """Every step of a setup replaced by its name in the returned list."""
    calls = []
    monkeypatch.setattr(box_create, "relay", lambda: None)
    monkeypatch.setattr(box_create, "last_poll", lambda node, client: 7.0)
    monkeypatch.setattr(box_create, "free_name", lambda node, client: calls.append("free"))
    monkeypatch.setattr(box, "wake", lambda item: calls.append("wake"))
    monkeypatch.setattr(box, "push_env", lambda item: calls.append("env"))
    monkeypatch.setattr(box_create, "install", lambda item: calls.append("install") or "")
    monkeypatch.setattr(box_create, "carry_acceptance", lambda item: calls.append("accept"))
    monkeypatch.setattr(box_create, "joined", lambda item: False)
    monkeypatch.setattr(box_create, "join", lambda item: calls.append("join"))
    monkeypatch.setattr(box_create, "restart_bridge", lambda item: calls.append("restart"))
    monkeypatch.setattr(box_create, "wait_online", lambda node, after, client: calls.append(f"online after {after:g}"))
    monkeypatch.setattr(box_create, "missing_logins", lambda item: {})
    return calls


def live(*args):
    return CliRunner().invoke(build_live_group(["one-conv"]), ["box", *args])


# --- Renting ------------------------------------------------------------------------------------


def test_rent_registers_the_workspace(coder):
    box_create.rent("review-1", box.Defaults(), run=coder.run)
    assert box.load()["review-1"].server == "me/review-1"


def test_rent_asks_for_a_long_running_time(coder):
    box_create.rent("review-1", box.Defaults(), run=coder.run)
    assert ["--stop-after", "24h"] == coder.calls[1][-3:-1]


def test_rent_gives_the_box_the_default_references(coder):
    box_create.rent("review-1", box.Defaults(env={"CODEX_ACCESS_TOKEN": REFERENCE}), run=coder.run)
    assert box.load()["review-1"].env == {"CODEX_ACCESS_TOKEN": REFERENCE}


def test_rent_refuses_the_name_of_an_existing_workspace(coder):
    coder.vms["desk"] = "running"
    with pytest.raises(box.BoxError, match="exists already"):
        box_create.rent("desk", box.Defaults(), run=coder.run)


def test_the_name_of_an_unrelated_node_is_never_rented(coder, monkeypatch):
    monkeypatch.setattr(box_create.nodes, "listed", lambda client: [{"node": "studio"}])
    with pytest.raises(box.BoxError, match="already a node"):
        box_create.rent("studio", box.Defaults(), run=coder.run)
    assert coder.vms == {}


def test_a_workspace_still_starting_is_not_offered_for_registration(coder):
    coder.vms["desk"] = "starting"
    with pytest.raises(box.BoxError, match="may be creating it"):
        box_create.rent("desk", box.Defaults(), run=coder.run)


def test_a_workspace_that_exists_is_not_registered_by_rent(coder):
    coder.vms["desk"] = "running"
    with pytest.raises(box.BoxError):
        box_create.rent("desk", box.Defaults(), run=coder.run)
    assert box.load() == {}


def test_a_failed_build_stays_registered_so_it_can_be_deleted(coder):
    coder.fails = True
    with pytest.raises(box.BoxError, match="quota exceeded"):
        box_create.rent("review-1", box.Defaults(), run=coder.run)
    assert "review-1" in box.load()


@pytest.mark.parametrize("name", ["Review", "a--b", "-a", "a_b", "a" * 33, "a;b", ""])
def test_a_name_coder_or_the_relay_refuses_is_refused_first(name):
    with pytest.raises(box.BoxError):
        box_create.check_name(name)


# --- Setup --------------------------------------------------------------------------------------


def test_a_new_box_goes_through_every_step(steps):
    box_create.set_up(CREATED)
    assert steps == ["wake", "install", "accept", "join", "online after 7", "env"]


def test_a_joined_box_keeps_its_token(steps, monkeypatch):
    monkeypatch.setattr(box_create, "joined", lambda item: True)
    box_create.set_up(CREATED)
    assert steps == ["wake", "install", "accept", "restart", "online after 7", "env"]


def test_creating_again_finishes_a_registered_box(steps, monkeypatch):
    box.save({"review-1": CREATED})
    monkeypatch.setattr(box, "state", lambda item, run=None: "running")
    box_create.create("review-1")
    assert steps[0] == "wake"


def test_a_box_deleted_outside_one_conv_is_rented_again(steps, monkeypatch):
    box.save({"review-1": CREATED})
    rented = []
    monkeypatch.setattr(box, "state", lambda item: "deleted")
    monkeypatch.setattr(box_create, "remove", lambda item: None)
    monkeypatch.setattr(box_create, "rent", lambda name, defaults, by: rented.append(name) or CREATED)
    box_create.create("review-1")
    assert rented == ["review-1"]


@pytest.mark.parametrize("known, expected", [({}, False), ({"review-1": CREATED}, True)])
def test_only_a_registered_box_may_get_its_nodes_token_replaced(steps, monkeypatch, known, expected):
    box.save(known)
    monkeypatch.setattr(box, "state", lambda item, run=None: "running")
    monkeypatch.setattr(box_create, "rent", lambda name, defaults, by: CREATED)
    box_create.create("review-1")
    assert ("free" in steps) is expected


@pytest.fixture
def silent(steps, monkeypatch):
    """A joined box whose bridge polls only after it joined again; records each join's `replace`."""
    joins = []

    def wait(*args):
        if not joins:
            raise box_create.NotPolling("silent")
    monkeypatch.setattr(box_create, "joined", lambda item: True)
    monkeypatch.setattr(box_create, "restart_bridge", lambda item: None)
    monkeypatch.setattr(box_create, "join", lambda item: joins.append(item.node))
    monkeypatch.setattr(box_create, "wait_online", wait)
    return joins


def test_a_box_whose_token_was_revoked_joins_again(silent):
    box_create.set_up(CREATED, replace=True)
    assert silent == ["review-1"]


def test_a_silent_box_never_joins_over_another_machines_node(silent, monkeypatch):
    def foreign(node, client):
        raise box.BoxError("an invite of studio")
    monkeypatch.setattr(box_create, "free_name", foreign)
    with pytest.raises(box.BoxError, match="studio"):
        box_create.set_up(CREATED, replace=True)
    assert silent == []


def test_without_replace_a_silent_box_keeps_its_token(silent):
    with pytest.raises(box_create.NotPolling):
        box_create.set_up(CREATED)
    assert silent == []


def test_a_broker_repair_may_replace_the_token_of_the_askers_box(monkeypatch):
    box.save({"review-1": dataclasses.replace(CREATED, by="studio")})
    asked = []
    monkeypatch.setattr(box_create, "set_up", lambda item, replace=False: asked.append(replace) or {})
    box_create.handle_remote({"kind": "box-repair", "name": "review-1"}, "studio/bridge")
    assert asked == [True]


def test_a_relay_out_of_reach_never_replaces_a_token(monkeypatch):
    def cut(client):
        raise hubclient.HubUnavailable("no route")
    monkeypatch.setattr(box_create.nodes, "listed", cut)
    clock = iter([0.0, 1000.0])
    with pytest.raises(box.BoxError) as error:
        box_create.wait_online("review-1", 1.0, None, sleep=lambda _: None, clock=lambda: next(clock))
    assert not isinstance(error.value, box_create.NotPolling)


def test_a_bad_reference_is_known_before_a_vm_is_rented(steps, monkeypatch):
    rented = []

    def locked(item, run=None):
        raise box.BoxError("locked")
    monkeypatch.setattr(box, "check_secrets", locked)
    monkeypatch.setattr(box_create, "rent", lambda *args: rented.append(args))
    with pytest.raises(box.BoxError, match="locked"):
        box_create.create("review-1", box.Defaults({"CODEX_ACCESS_TOKEN": REFERENCE}, "work"))
    assert rented == []


@pytest.mark.parametrize("fails, stored", [(True, REFERENCE), (False, "op://Work/new/token")])
def test_a_new_reference_is_stored_only_once_the_box_has_it(monkeypatch, fails, stored):
    def set_up(item, replace=False, say=None):
        if fails:
            raise box.BoxError("no network")
        return {}
    box.save({"review-1": dataclasses.replace(CREATED, env={"A": REFERENCE}, op_account="work")})
    monkeypatch.setattr(box, "state", lambda item, run=None: "running")
    monkeypatch.setattr(box, "check_secrets", lambda item, run=None: None)
    monkeypatch.setattr(box_create, "set_up", set_up)
    new = {"A": "op://Work/new/token"}
    with contextlib.suppress(box.BoxError):
        box_create.create("review-1", box.Defaults(new, "work"), given=new)
    assert box.load()["review-1"].env["A"] == stored


OWN, OTHER = {"A": REFERENCE}, {"B": "op://Work/b/token"}


@pytest.mark.parametrize("given, defaults, stored", [
    (OTHER, OTHER, OWN | OTHER), ({}, {}, OWN), ({}, OTHER, OWN | OTHER), ({}, {"A": "op://Work/new/token"}, OWN),
    ({"A": "op://Work/new/token"}, {"A": "op://Work/new/token"}, {"A": "op://Work/new/token"}),
])
def test_a_registered_box_gets_what_is_given_and_what_it_lacks(given, defaults, stored):
    item = dataclasses.replace(CREATED, env=OWN, op_account="work")
    assert box_create.with_references(item, given, box.Defaults(defaults, "work")).env == stored


def test_a_kept_reference_never_changes_account():
    item = dataclasses.replace(CREATED, env=OWN, op_account="work")
    with pytest.raises(box.BoxError, match="keeps A from the 1Password account work"):
        box_create.with_references(item, OTHER, box.Defaults(OTHER, "home"))


def test_a_reference_that_cannot_be_read_does_not_replace_a_good_one(steps, monkeypatch):
    def locked(item, run=None):
        raise box.BoxError("locked")
    box.save({"review-1": dataclasses.replace(CREATED, env=OWN, op_account="work")})
    monkeypatch.setattr(box, "state", lambda item, run=None: "running")
    monkeypatch.setattr(box, "check_secrets", locked)
    with pytest.raises(box.BoxError, match="locked"):
        box_create.create("review-1", box.Defaults(OTHER, "work"), given=OTHER)
    assert box.load()["review-1"].env == OWN


def refusing(status):
    def revoke(client, node):
        raise hubclient.HubRefused(status, "no")
    return revoke


def test_a_name_without_a_token_is_free(monkeypatch):
    monkeypatch.setattr(box_create.nodes, "revoke", refusing(404))
    assert box_create.free_name("review-1", None) is None


@pytest.mark.parametrize("status", [403, 409])
def test_a_token_the_relay_protects_is_kept(monkeypatch, status):
    monkeypatch.setattr(box_create.nodes, "revoke", refusing(status))
    with pytest.raises(box.BoxError, match="taken on the relay"):
        box_create.free_name("review-1", None)


@pytest.mark.parametrize("command", [("defaults",), ("create", "review-1")])
def test_defaults_are_never_read_from_another_account(monkeypatch, command):
    monkeypatch.setattr(box_create, "logged_in", lambda: True)
    box.save_defaults(box.Defaults({"A": REFERENCE}, "work"))
    assert "in the 1Password account work" in live(*command, "--op-account", "home").output


def test_an_unexpected_failure_ends_the_job(monkeypatch):
    def create(name, by, say):
        raise KeyError("s3cret")
    monkeypatch.setattr(box_create, "create", create)
    monkeypatch.setitem(box_create._jobs, "review-1", {"state": "creating", "step": "", "by": "studio"})
    box_create._job("review-1", "studio")
    assert box_create._jobs["review-1"]["error"].startswith("KeyError, see")


@pytest.mark.parametrize("options", [(), ("--yes",)])
def test_create_is_refused_when_nobody_can_rent(monkeypatch, options):
    monkeypatch.setattr(box_create, "logged_in", lambda: False)
    monkeypatch.setattr(box_create, "_remote", lambda: "")
    assert "no Coder login here" in live("create", "review-1", *options).output


def test_a_bare_value_given_as_a_variable_is_not_repeated():
    assert "s3cret" not in live("defaults", "--env", "s3cret", "--yes").output


def test_an_ssh_error_is_not_repeated(secret_box):
    with pytest.raises(box.BoxError) as error:
        box.missing_env(secret_box, run=lambda argv, **kw: done(code=box.SSH_FAILED, stderr="canary"))
    assert "canary" not in str(error.value)


def test_a_second_creation_of_one_name_is_refused(steps):
    with box_create.sole_creator("review-1"), pytest.raises(box.BoxError, match="another command"):
        box_create.create("review-1")


def test_one_failed_box_does_not_stop_the_others(monkeypatch):
    def create(name, defaults, say, given):
        if name == "bad":
            raise box.BoxError("no capacity")
        return {}
    monkeypatch.setattr(box_create, "create", create)
    assert box_create.create_all(["bad", "good"])["good"] == {}


@pytest.mark.parametrize("status, expected", [("running: node review-1 via https://hub", True),
                                              ("not running: node review-1 via https://hub", True),
                                              ("running: node review-10 via https://hub", False),
                                              ("not configured", False)])
def test_a_box_is_joined_once_it_holds_its_nodes_token(monkeypatch, status, expected):
    monkeypatch.setattr(box, "run_on", lambda item, command, timeout: done(status))
    assert box_create.joined(CREATED) is expected


def test_only_a_poll_newer_than_the_start_counts_as_online(monkeypatch):
    polls = iter([100.0, 100.0, 130.0])
    monkeypatch.setattr(box_create, "last_poll", lambda node, client: next(polls))
    waited = []
    box_create.wait_online("review-1", 100.0, None, sleep=waited.append, clock=lambda: 0.0)
    assert len(waited) == 2


def test_a_network_cut_while_waiting_is_waited_out(monkeypatch):
    answers = iter([hubclient.HubUnavailable("no route"), [{"node": "review-1", "seen": 130.0}]])

    def listed(client):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(box_create.nodes, "listed", listed)
    assert box_create.wait_online("review-1", 100.0, None, sleep=lambda _: None, clock=lambda: 0.0) is None


def test_a_bridge_that_never_polls_is_named(monkeypatch):
    monkeypatch.setattr(box_create, "last_poll", lambda node, client: 100.0)
    ticks = iter([0.0, 1000.0])
    with pytest.raises(box.BoxError, match="did not poll the relay"):
        box_create.wait_online("review-1", 100.0, None, sleep=lambda _: None, clock=lambda: next(ticks))


def test_the_box_gets_the_callers_codex_version():
    assert "@openai/codex@0.177.4" in box_setup.user_script("Me", "me@example.com", "0.177.4")


@pytest.fixture
def fake_bin(tmp_path):
    """A folder that is the whole PATH of a script, with a stub for each tool given."""
    def make(*tools, **bodies):
        for tool in ("bash", "sh", "mkdir", "ln", "touch", "grep", "cut", "cat", "mv", "git"):
            (tmp_path / tool).symlink_to(shutil.which(tool))
        for tool in tools:
            bodies.setdefault(tool, "raise SystemExit(0)")
        for tool, body in bodies.items():
            (tmp_path / tool).write_text(f"#!{sys.executable}\n{body}\n")
            (tmp_path / tool).chmod(0o755)
        (tmp_path / "home").mkdir()
        return {"PATH": str(tmp_path), "HOME": str(tmp_path / "home")}
    return make


# --- What the user accepted ---------------------------------------------------------------------

ACCEPTED = "skipDangerousModePermissionPrompt"


@pytest.fixture
def carried(monkeypatch, tmp_path):
    """Carry this machine's Claude Code settings to a box; returns the scripts the box was sent."""
    def carry(settings):
        sent = []
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        (tmp_path / "settings.json").write_text(json.dumps(settings))
        monkeypatch.setattr(box, "run_on", lambda item, command, stdin=None, **_: sent.append(stdin) or done())
        box_create.carry_acceptance(CREATED)
        return sent
    return carry


def test_a_new_box_takes_over_the_mode_accepted_here(carried):
    assert carried({ACCEPTED: True}) == [box_setup.accept_script([ACCEPTED])]


def test_a_mode_never_accepted_here_is_not_accepted_on_the_box(carried):
    assert carried({}) == []


@pytest.fixture
def accept_on_box(tmp_path):
    """Run the box's script over its Claude Code settings; returns the settings it leaves."""
    def accept(before):
        path = tmp_path / ".claude" / "settings.json"
        if before is not None:
            path.parent.mkdir()
            path.write_text(json.dumps(before))
        subprocess.run(["bash", "-s"], input=box_setup.accept_script([ACCEPTED]), text=True, check=True,
                       env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]})
        return json.loads(path.read_text())
    return accept


@pytest.mark.parametrize(("before", "after"), [
    (None, {ACCEPTED: True}),
    ({"model": "opus"}, {"model": "opus", ACCEPTED: True}),
    ({ACCEPTED: False}, {ACCEPTED: False}),
], ids=["no-settings", "keeps-the-others", "keeps-a-refusal"])
def test_the_box_records_the_acceptance(accept_on_box, before, after):
    assert accept_on_box(before) == after


def test_a_failed_download_stops_the_setup(fake_bin):
    env = fake_bin("uv", "prek", curl="raise SystemExit(22)")
    assert subprocess.run([shutil.which("bash"), "-s"], input=box_setup.tools_script("Me", "me@example.com"), env=env,
                          text=True, capture_output=True).returncode != 0


def test_the_bridge_restart_never_becomes_the_bridge(monkeypatch):
    commands = []
    monkeypatch.setattr(box, "checked", lambda item, what, command, **kw: commands.append(command))
    box_create.restart_bridge(CREATED)
    assert [part.split()[2:] for part in commands[0].split(" && ")] == [["install", "--yes"], ["serve", "--install", "--yes"]]


def test_a_remote_step_past_its_limit_is_named():
    def run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 5)
    with pytest.raises(box.BoxError, match="restarting the bridge failed: no answer within 5s"):
        box.checked(CREATED, "restarting the bridge", "true", timeout=5, run=run)


def test_a_tool_that_did_not_install_is_named(fake_bin):
    env = fake_bin(*(tool for tool in box_setup.TOOLS if tool not in ("git", "claude")))
    found = subprocess.run([shutil.which("bash"), "-s"], input=box_setup.codex_script(), env=env, text=True, capture_output=True)
    assert found.stderr.strip() == "still missing after the installation: claude"


def test_one_conv_on_the_box_is_checked_out_at_the_callers_commit():
    assert f"checkout -q --detach {'a' * 40}" in box_setup.one_conv_script("a" * 40)


# --- Logins -------------------------------------------------------------------------------------


def test_a_rejected_token_is_reported_as_a_missing_login(monkeypatch):
    item = box.Box("review-1", "coder", "me/review-1", "", env={"CODEX_ACCESS_TOKEN": REFERENCE})
    monkeypatch.setattr(box, "run_on", lambda item, command, timeout: done(code="codex" in command and 1))
    assert box_create.missing_logins(item) == {"codex": "codex login --device-auth"}


def test_logins_are_checked_with_the_variables_agents_get(monkeypatch):
    commands = []
    item = box.Box("review-1", "coder", "me/review-1", "", env={"CODEX_ACCESS_TOKEN": REFERENCE})
    monkeypatch.setattr(box, "run_on", lambda item, command, timeout: commands.append(command) or done())
    box_create.missing_logins(item)
    assert "for name in CODEX_ACCESS_TOKEN; do eval" in commands[0]


# --- Readiness ----------------------------------------------------------------------------------


@pytest.fixture
def relay(monkeypatch):
    monkeypatch.setattr(box_create, "relay", lambda: None)
    monkeypatch.setattr(box_create.nodes, "listed", lambda client: [])
    monkeypatch.setattr(box_create, "_remote", lambda node="": "")
    monkeypatch.setattr(box_create, "logged_in", lambda: False)


def test_an_unknown_node_is_never_rented_without_being_asked(relay):
    with pytest.raises(box.BoxError, match="--create"):
        box_create.ready("typo")


def test_an_unreachable_relay_is_a_box_error(relay, monkeypatch):
    def cut(client):
        raise hubclient.HubUnavailable("no route")
    monkeypatch.setattr(box_create.nodes, "listed", cut)
    with pytest.raises(box.BoxError, match="relay does not answer"):
        box_create.ready("review-1")


def test_no_login_anywhere_says_how_to_get_one(relay):
    with pytest.raises(box.BoxError, match="--accept-boxes"):
        box_create.ready("review-1", create_it=True)


@pytest.mark.parametrize("fields, expected", [({"refresh": True}, "push"), ({}, "ensure")])
def test_only_a_start_on_purpose_renews_the_variables(relay, monkeypatch, fields, expected):
    given = []
    box.save({"review-1": CREATED})
    monkeypatch.setattr(box_create, "last_poll", lambda node, client: 1.0)
    monkeypatch.setattr(box_create, "wait_online", lambda *args: None)
    monkeypatch.setattr(box, "state", lambda item, run=None: box.RUNNING)
    monkeypatch.setattr(box, "push_env", lambda item: given.append("push"))
    monkeypatch.setattr(box, "ensure_env", lambda item: given.append("ensure"))
    box_create.handle_remote({"kind": "box-start", "name": "review-1"} | fields, "studio/user")
    assert given == [expected]


def test_box_start_asks_the_broker_to_renew(monkeypatch):
    asked = {}
    monkeypatch.setattr(box_create, "_remote", lambda node="": "mac")
    monkeypatch.setattr(box_create, "_ask", lambda broker, kind, **fields: asked.update(fields) or {})
    live("start", "review-1", "--yes")
    assert asked.get("refresh") is True


def test_a_box_starts_its_bridge_before_anyone_logs_in(relay, monkeypatch):
    calls = []
    monkeypatch.setattr(box_create, "last_poll", lambda node, client: 1.0)
    monkeypatch.setattr(box, "state", lambda item, run=None: box.STOPPED)
    monkeypatch.setattr(box, "start", lambda item: True)
    monkeypatch.setattr(box, "run_on", lambda *args, **kw: calls.append("ssh") or done("CODEX_ACCESS_TOKEN\n"))
    monkeypatch.setattr(box_create, "wait_online", lambda *args: calls.append("online"))
    box_create.power_on(box.Box("review-1", "coder", "me/review-1", "", env={"CODEX_ACCESS_TOKEN": REFERENCE}))
    assert calls[0] == "online"


def test_an_answering_box_that_lost_its_variables_gets_them_again(relay, monkeypatch):
    box.save({"review-1": CREATED})
    pushed = []
    monkeypatch.setattr(box, "state", lambda item, run=None: "running")
    monkeypatch.setattr(box_create, "last_poll", lambda node, client: box_create.time.time())
    monkeypatch.setattr(box, "missing_env", lambda item, run=None: ["CODEX_ACCESS_TOKEN"])
    monkeypatch.setattr(box, "push_env", lambda item, run=None: pushed.append(item.node))
    box_create.ready("review-1")
    assert pushed == ["review-1"]


def test_a_ready_box_of_this_machine_names_the_variables_it_was_given(relay, monkeypatch):
    box.save({"review-1": box.Box("review-1", "coder", "me/review-1", "", env={"CODEX_ACCESS_TOKEN": REFERENCE})})
    monkeypatch.setattr(box_create, "power_on", lambda item, say=None: None)
    assert box_create.ready("review-1") == ["CODEX_ACCESS_TOKEN"]


def test_a_ready_box_of_another_machine_names_the_variables_that_machine_gave_it(relay, monkeypatch):
    monkeypatch.setattr(box_create.nodes, "listed", lambda client: [{"node": "review-1"}])
    monkeypatch.setattr(box_create, "_remote", lambda node="": "studio")
    monkeypatch.setattr(box_create, "_ask", lambda broker, kind, **fields: {"node": "review-1", "env": ["CODEX_ACCESS_TOKEN"]})
    assert box_create.ready("review-1") == ["CODEX_ACCESS_TOKEN"]


def test_a_ready_box_of_a_machine_that_names_no_variable_has_none_known(relay, monkeypatch):
    monkeypatch.setattr(box_create.nodes, "listed", lambda client: [{"node": "review-1"}])
    monkeypatch.setattr(box_create, "_remote", lambda node="": "studio")
    monkeypatch.setattr(box_create, "_ask", lambda broker, kind, **fields: {"node": "review-1"})
    assert box_create.ready("review-1") == []


def test_a_box_rented_through_another_machine_has_the_variables_that_machine_lists(relay, monkeypatch):
    monkeypatch.setattr(box_create, "_ask", lambda broker, kind, **fields: {"boxes": [
        {"node": "other", "env": ["X"]}, {"node": "review-1", "env": ["CODEX_ACCESS_TOKEN"]}]})
    assert box_create.given("review-1", "studio") == ["CODEX_ACCESS_TOKEN"]


def test_a_box_whose_keeper_does_not_answer_has_no_variable_known(relay, monkeypatch):
    def cut(broker, kind, **fields):
        raise box.BoxError("studio: no answer")
    monkeypatch.setattr(box_create, "_ask", cut)
    assert box_create.given("review-1", "studio") == []


# --- Deleting -----------------------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(box_create.hubclient, "configured", lambda: "relay")


def test_removing_a_box_revokes_its_relay_token(client, monkeypatch):
    box.save({"review-1": CREATED})
    revoked = []
    monkeypatch.setattr(box, "state", lambda item, run=None: "running")
    monkeypatch.setattr(box, "delete", lambda item: None)
    monkeypatch.setattr(box_create.nodes, "revoke", lambda client, node: revoked.append(node))
    box_create.remove(CREATED)
    assert revoked == ["review-1"]


def test_removing_waits_for_the_relays_lease_to_end(client, monkeypatch):
    answers = iter([hubclient.HubRefused(409, "online"), None])

    def revoke(client, node):
        if error := next(answers):
            raise error
    monkeypatch.setattr(box, "state", lambda item: "deleted")
    monkeypatch.setattr(box_create.nodes, "revoke", revoke)
    waited = []
    box_create.remove(CREATED, sleep=waited.append, clock=lambda: 0.0)
    assert waited == [5.0]


def test_a_token_only_another_machine_may_revoke_ends_the_removal(client, monkeypatch):
    def refuse(client, node):
        raise hubclient.HubRefused(403, "only the node that invited it")
    monkeypatch.setattr(box, "state", lambda item: "deleted")
    monkeypatch.setattr(box_create.nodes, "revoke", refuse)
    waited = []
    box_create.remove(CREATED, sleep=waited.append, clock=lambda: 0.0)
    assert waited == []


def test_the_invite_is_on_no_command_line(monkeypatch):
    commands = []
    monkeypatch.setattr(box_create.bridge, "settings", lambda: {"hub": "https://hub.example.test", "token": "t"})
    monkeypatch.setattr(box_create.invite, "create", lambda *args: {"node": "review-1", "code": "c0de"})
    monkeypatch.setattr(box, "checked", lambda item, what, command, **kw: commands.append(command))
    box_create.join(CREATED)
    assert "c0de" not in commands[0]


# --- For another node ---------------------------------------------------------------------------


@pytest.fixture
def broker(monkeypatch):
    box.save({"review-1": CREATED})
    box_create._jobs.clear()
    monkeypatch.setattr(box_create, "power_on", lambda item, refresh=False: None)
    monkeypatch.setattr(box, "stop", lambda item: True)


@pytest.mark.parametrize("kind", ["box-stop", "box-delete", "box-repair", "box-upgrade", "box-status"])
def test_a_node_cannot_touch_a_box_another_one_asked_for(broker, kind):
    with pytest.raises(box.BoxError, match="no box review-1 was created for studio"):
        box_create.handle_remote({"kind": kind, "name": "review-1", "commit": "a" * 40}, "studio/user")


@pytest.mark.parametrize("kind", ["box-start", "box-stop", "box-delete", "box-repair", "box-upgrade"])
def test_a_workspace_that_is_not_registered_is_out_of_reach(broker, kind):
    with pytest.raises(box.BoxError, match="no box desk"):
        box_create.handle_remote({"kind": kind, "name": "desk"}, "laptop/user")


def test_any_node_may_wake_a_registered_box(broker):
    assert box_create.handle_remote({"kind": "box-start", "name": "review-1"}, "studio/user")["node"] == "review-1"


def test_a_woken_box_answers_with_the_names_of_its_variables_and_never_their_references(broker):
    box.save({"review-1": box.Box("review-1", "coder", "me/review-1", "", by="laptop", env={"B_TOKEN": REFERENCE,
                                                                                         "A_TOKEN": REFERENCE})})
    assert box_create.handle_remote({"kind": "box-start", "name": "review-1"}, "studio/user")["env"] == ["A_TOKEN", "B_TOKEN"]


def test_a_list_names_variables_and_never_their_references(broker, monkeypatch):
    box.save({"review-1": box.Box("review-1", "coder", "me/review-1", "", env={"CODEX_ACCESS_TOKEN": REFERENCE})})
    monkeypatch.setattr(box, "state", lambda item, run=None: "running")
    assert box_create.handle_remote({"kind": "box-list"}, "studio/user")["boxes"] == [
        {"node": "review-1", "state": "running", "env": ["CODEX_ACCESS_TOKEN"], "mine": False}]


def test_a_broker_says_whom_its_boxes_commit_as(monkeypatch):
    box.save({})
    monkeypatch.setattr(box_setup, "git_identity", lambda: ("Ada", "ada@example.test"))
    assert box_create.handle_remote({"kind": "box-list"}, "laptop/user")["identity"] == "Ada <ada@example.test>"


def test_a_box_created_for_a_node_is_recorded_as_its_own(broker, monkeypatch):
    seen = []
    monkeypatch.setattr(box_create, "create", lambda name, by, say: seen.append(by) or {})
    monkeypatch.setattr(box_create, "own_version", lambda: "")
    monkeypatch.setattr(box_create.threading, "Thread", lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))
    box_create.handle_remote({"kind": "box-create", "name": "review-2"}, "laptop/user")
    assert seen == ["laptop"]


def test_a_failed_creation_tells_the_asker_why(broker, monkeypatch):
    def fail(name, by, say):
        raise box.BoxError("no capacity")
    monkeypatch.setattr(box_create, "create", fail)
    monkeypatch.setattr(box_create.threading, "Thread", lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))
    box_create.handle_remote({"kind": "box-create", "name": "review-2"}, "laptop/user")
    assert box_create.handle_remote({"kind": "box-status", "name": "review-2"}, "laptop/user")["error"] == "no capacity"


def test_a_creation_lost_with_the_bridge_says_to_ask_again(broker):
    assert "ask for it again" in box_create.handle_remote({"kind": "box-status", "name": "review-1"}, "laptop/user")["error"]


def test_an_upgrade_takes_a_commit_and_nothing_else(broker):
    with pytest.raises(box.BoxError, match="40 hexadecimal"):
        box_create.handle_remote({"kind": "box-upgrade", "name": "review-1", "commit": "HEAD; reboot"}, "laptop/user")


# --- Commands -----------------------------------------------------------------------------------


def test_create_without_yes_rents_nothing(monkeypatch):
    monkeypatch.setattr(box_create, "logged_in", lambda: True)
    monkeypatch.setattr(box_create, "create_all", lambda *args, **kw: pytest.fail("rented a VM"))
    assert "DRY-RUN" in live("create", "review-1").output


def test_create_exits_non_zero_when_a_box_failed(monkeypatch):
    monkeypatch.setattr(box_create, "logged_in", lambda: True)
    monkeypatch.setattr(box_create, "create_all", lambda nodes, defaults, say, broker, given: {"review-1": box.BoxError("no capacity")})
    assert live("create", "review-1", "--yes").exit_code == 1


def test_a_taken_name_comes_with_no_advice_to_delete_it(monkeypatch):
    monkeypatch.setattr(box_create, "logged_in", lambda: True)
    monkeypatch.setattr(box_create, "create_all", lambda nodes, defaults, say, broker, given: {"desk": box.BoxError("exists already")})
    assert "--delete-vm" not in live("create", "desk", "--yes").output


def test_defaults_refuse_a_value_instead_of_a_reference():
    assert "not a value" in live("defaults", "--env", "CODEX_ACCESS_TOKEN=abc", "--yes").output


def test_defaults_are_stored():
    live("defaults", "--env", f"CODEX_ACCESS_TOKEN={REFERENCE}", "--op-account", "work", "--yes")
    assert box.load_defaults() == box.Defaults({"CODEX_ACCESS_TOKEN": REFERENCE}, "work")


# --- Registry -----------------------------------------------------------------------------------


def test_a_coder_box_is_loaded_back():
    box.save({"review-1": CREATED})
    assert box.load() == {"review-1": CREATED}


def test_a_scaleway_box_keeps_its_references():
    item = box.Box("cloud", "scaleway", "srv-1", "fr-par-1", env={"CODEX_ACCESS_TOKEN": REFERENCE})
    box.save({"cloud": item})
    assert box.load() == {"cloud": item}


def test_a_released_bridge_can_read_every_saved_box():
    item = box.Box("cloud", "scaleway", "srv-1", "fr-par-1", env={"CODEX_ACCESS_TOKEN": REFERENCE})
    box.save({"cloud": item, "review-1": CREATED})
    assert {node: set(row) for node, row in json.loads(box.registry_path().read_text()).items()} == {"cloud": OLD_FIELDS}


def test_a_field_from_a_newer_version_is_ignored():
    box.save({"review-1": CREATED})
    rows = json.loads(box.more_path().read_text())
    rows["review-1"]["colour"] = "blue"
    box.more_path().write_text(json.dumps(rows))
    assert box.load() == {"review-1": CREATED}


# --- Variables ----------------------------------------------------------------------------------


@pytest.fixture
def secret_box():
    return box.Box("review-1", "coder", "me/review-1", "", env={"CODEX_ACCESS_TOKEN": REFERENCE}, op_account="work")


def test_the_reference_is_read_from_the_stored_account(secret_box):
    calls = []
    box.push_env(secret_box, run=lambda argv, **kw: calls.append(argv) or done("s3cret"))
    assert calls[0] == ["op", "read", "--no-newline", "--account", "work", REFERENCE]


def test_no_secret_is_on_a_command_line(secret_box):
    calls = []
    box.push_env(secret_box, run=lambda argv, **kw: calls.append(argv) or done("s3cret"))
    assert "s3cret" not in json.dumps(calls)


def test_a_silent_1password_says_to_unlock_it(secret_box):
    def run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 60)
    with pytest.raises(box.BoxError, match="unlock it"):
        box.push_env(secret_box, run=run)


def test_codex_is_told_to_keep_quiet_before_the_variables_arrive(secret_box):
    calls = []
    box.push_env(secret_box, run=lambda argv, **kw: calls.append(argv[-1]) or done("s3cret"))
    assert ["CODEX_ACCESS_TOKEN" in calls[1], "source-file" in calls[2]] == [True, True]


def test_no_variable_is_sent_when_codex_would_write_it_down(secret_box):
    calls = []

    def run(argv, **kw):
        calls.append(argv[-1])
        return done("s3cret") if argv[0] == "op" else done(code=1, stderr="not valid TOML")
    with pytest.raises(box.BoxError, match="were not sent"):
        box.push_env(secret_box, run=run)
    assert not any("source-file" in line for line in calls)


def test_a_refused_variable_is_not_shown(secret_box):
    def run(argv, **kw):
        if "tmux" in argv[-1]:
            return done(code=1, stderr="bad line s3cret")
        return done("s3cret")
    with pytest.raises(box.BoxError) as error:
        box.push_env(secret_box, run=run)
    assert "s3cret" not in str(error.value)


def test_what_1password_prints_stays_out_of_reports(secret_box):
    with pytest.raises(box.BoxError) as error:
        box.push_env(secret_box, run=lambda argv, **kw: done(code=1, stderr="op-canary"))
    assert "op-canary" not in str(error.value)


@pytest.mark.parametrize("stderr, advice", [
    ('found no accounts for filter "work"', "op account add"),
    ("\"codex\" isn't an item in the \"Work\" vault", "names an item that is not there"),
    ("\"Work\" isn't a vault in this account", "names a vault"),
    ("item 'Work/codex' does not have a field 'token'", "names a field"),
    ("You are not currently signed in", "unlock it"),
    ("authorization prompt dismissed, please try again", "approve it"),
    ("something new", "check that the item is there"),
])
def test_each_1password_failure_says_what_to_do(secret_box, stderr, advice):
    with pytest.raises(box.BoxError, match=advice):
        box.push_env(secret_box, run=lambda argv, **kw: done(code=1, stderr=stderr))


def test_a_1password_failure_names_the_variable(secret_box):
    with pytest.raises(box.BoxError, match="CODEX_ACCESS_TOKEN for review-1"):
        box.push_env(secret_box, run=lambda argv, **kw: done(code=1, stderr="not currently signed in"))


def test_a_reference_without_its_account_is_never_read(secret_box):
    calls = []
    with pytest.raises(box.BoxError, match="--op-account"):
        box.push_env(dataclasses.replace(secret_box, op_account=""), run=lambda argv, **kw: calls.append(argv))
    assert calls == []


def test_defaults_with_references_need_an_account():
    assert "--op-account" in live("defaults", "--env", f"CODEX_ACCESS_TOKEN={REFERENCE}", "--yes").output


def test_only_absent_variables_are_missing(secret_box):
    assert box.missing_env(secret_box, run=lambda argv, **kw: done("PATH\nCODEX_ACCESS_TOKEN\n")) == []


def test_an_unreachable_box_is_not_taken_for_one_without_variables(secret_box):
    with pytest.raises(box.BoxError, match="cannot be reached"):
        box.missing_env(secret_box, run=lambda argv, **kw: done(code=255))


# --- The provider's own stop time ---------------------------------------------------------------


@pytest.fixture
def keeper():
    """A keeper whose clock is `seen.now`, with one Coder box."""
    box.save({"review-1": CREATED})
    seen = SimpleNamespace(now=1000.0, extended=[], stopped=[], sessions=[], active=False)
    made = box.Keeper(idle_seconds=60, check_seconds=1, clock=lambda: seen.now, logins=lambda item: [],
                      stopper=lambda item: seen.stopped.append(item.node) or True,
                      extender=lambda item: seen.extended.append(item.node), active=lambda item, idle: seen.active)
    client = SimpleNamespace(request=lambda method, path: {"sessions": seen.sessions})

    def look(at):
        seen.now = at
        made.poll(client)
        if made.worker:
            made.worker.join(timeout=5)
    seen.look = look
    return seen


def test_a_working_box_gets_more_time_every_hour(keeper):
    keeper.sessions = [{"node": "review-1", "status": "busy"}]
    for at in (1000.0, 1000.0 + 1800, 1000.0 + 3600):
        keeper.look(at)
    assert keeper.extended == ["review-1"]


def test_a_box_whose_agents_wait_for_their_team_stays_on(keeper):
    keeper.active = True
    keeper.look(1000.0)
    keeper.look(1061.0)
    assert keeper.stopped == []


def test_an_idle_coder_box_is_powered_off(keeper):
    keeper.look(1000.0)
    keeper.look(1061.0)
    assert keeper.stopped == ["review-1"]


# --- The check at the end -----------------------------------------------------------------------


@pytest.fixture
def created(monkeypatch):
    """`box create` with the renting done; `codes` are what each box's check exits with."""
    codes = {}
    monkeypatch.setattr(box_create, "logged_in", lambda: True)
    monkeypatch.setattr(box_create, "create_all", lambda nodes, defaults, say, broker, given: {node: {} for node in nodes})
    monkeypatch.setattr(box_create, "finish", lambda nodes, cwd, say: {node: (codes[node], "report") for node in nodes})
    return codes


@pytest.mark.parametrize("first, second, expected", [(0, 0, 0), (0, 3, 3), (3, 1, 1), (0, 2, 1), (0, -9, 1), (3, -9, 1)])
def test_create_exits_with_the_worst_check(created, first, second, expected):
    created.update(a=first, b=second)
    assert live("create", "a", "b", "--yes").exit_code == expected


@pytest.fixture
def checking(monkeypatch, tmp_path):
    """Make `body` the program a check runs."""
    def program(body):
        launcher = tmp_path / "one-conv"
        launcher.write_text(f"#!{sys.executable}\nimport sys, time\n{body}\n")
        launcher.chmod(0o755)
        monkeypatch.setattr(box_create.service, "LAUNCHER", launcher)
    return program


def test_a_check_is_followed_while_it_runs(checking, tmp_path):
    """The program goes on only once its first line was heard."""
    heard = tmp_path / "heard"
    checking(f"""from pathlib import Path
print("ok bridge", file=sys.stderr, flush=True)
end = time.time() + 20
while not Path({str(heard)!r}).exists() and time.time() < end: time.sleep(0.01)
print("ready" if Path({str(heard)!r}).exists() else "nobody listened")""")
    assert box_create.prove("review-1", ".", say=lambda line: heard.write_text(line)) == (0, "ready")


def test_progress_names_its_box(checking):
    checking('print("ok bridge", file=sys.stderr)')
    said = []
    box_create.prove("review-1", ".", say=said.append)
    assert said == ["review-1: ok bridge"]


def test_a_check_without_a_report_gives_its_last_words(checking):
    checking('print("no relay", file=sys.stderr); sys.exit(1)')
    assert box_create.prove("review-1", ".") == (1, "no relay")


def test_a_check_that_never_ends_is_a_failure(checking, monkeypatch):
    checking("time.sleep(60)")
    monkeypatch.setattr(box_create, "CHECK_SECONDS", 0.5)
    assert box_create.prove("review-1", ".")[0] == -9


def test_a_check_out_of_time_ends_with_all_it_started(checking, monkeypatch):
    """The launcher only starts the program that checks, which holds the same pipes."""
    checking("import subprocess; subprocess.run([sys.executable, '-c', 'import time; time.sleep(8)'])")
    monkeypatch.setattr(box_create, "CHECK_SECONDS", 1)
    started = time.monotonic()
    box_create.prove("review-1", ".")
    assert time.monotonic() - started < 5


def test_boxes_of_one_call_are_each_others_peers(monkeypatch, tmp_path):
    peers = {}
    monkeypatch.setattr(box_create, "prove", lambda node, cwd, others, harnesses, say: (peers.setdefault(node, others), (0, ""))[1])
    box_create.finish(["a", "b"], str(tmp_path))
    assert peers == {"a": ["b"], "b": ["a"]}


def test_a_rented_box_that_fails_its_check_is_not_ready(relay, monkeypatch):
    monkeypatch.setattr(box_create, "logged_in", lambda: True)
    monkeypatch.setattr(box_create, "create", lambda node, say: {})
    monkeypatch.setattr(box_create, "finish", lambda nodes, cwd, say, harnesses: {"review-1": (1, "bridge: down")})
    with pytest.raises(box.BoxError, match="bridge: down"):
        box_create.ready("review-1", create_it=True)


def test_a_box_is_not_idle_because_this_machine_slept(keeper):
    keeper.look(1000.0)
    keeper.look(1000.0 + 2100)
    assert keeper.stopped == []


def test_a_box_idle_since_this_machine_woke_is_powered_off(keeper):
    keeper.look(1000.0)
    keeper.look(3100.0)
    keeper.look(3161.0)
    assert keeper.stopped == ["review-1"]


def test_a_workspace_that_is_stopping_is_started_once_it_stopped(coder):
    states, calls = iter(["stopping", "stopping", "stopped"]), []
    box.settled(CREATED, run=lambda argv, **kw: calls.append(argv) or done(json.dumps(
        [{"owner_name": "me", "name": "review-1", "latest_build": {"status": next(states)}}])), sleep=lambda _: None)
    assert len(calls) == 3


def test_a_coder_error_keeps_only_its_reason():
    noise = "2026 [debu] sdk response url=https://coder.example.test\nerror: A workspace build is already active."
    with pytest.raises(box.BoxError) as error:
        box.coder("start", "me/review-1", run=lambda argv, **kw: done(code=1, stderr=noise))
    assert "coder.example.test" not in str(error.value)


# --- Whether agents work there ------------------------------------------------------------------


@pytest.mark.parametrize("ago, expected", [(3.0, True), (90.0, False), (None, False)])
def test_a_box_is_active_while_its_swarm_needs_it(monkeypatch, ago, expected):
    monkeypatch.setattr(remote, "call", lambda *args, **kw: {"rows": [{"running": True}], "active_ago": ago})
    assert box.agents_active(CREATED, 60) is expected


def test_a_box_behind_a_network_cut_is_never_powered_off(monkeypatch):
    def cut(*args, **kw):
        raise remote.Unreachable("no answer")
    monkeypatch.setattr(remote, "call", cut)
    stopped = []
    box.Keeper(stopper=lambda item: stopped.append(item.node), logins=lambda item: [])._work([CREATED], [])
    assert stopped == []


def test_a_coder_box_that_hides_its_logins_is_never_powered_off():
    stopped = []
    logins = lambda item: box.ssh_logins(item, run=lambda argv, **kw: done(code=255))
    box.Keeper(stopper=lambda item: stopped.append(item.node), logins=logins, active=lambda item, idle: False)._work([CREATED], [])
    assert stopped == []


def test_a_scaleway_box_with_a_dead_bridge_is_still_powered_off(monkeypatch):
    def cut(*args, **kw):
        raise remote.Unreachable("no answer")
    monkeypatch.setattr(remote, "call", cut)
    assert box.agents_active(box.Box("cloud", "scaleway", "srv-1", "fr-par-1"), 60) is False


ANSWERS = {"refused": remote.Refused("bridge too old"), "cut": remote.Unreachable("offline")}
WHO = {"cut": done(code=255), "ssh": done(code=255), "login": done("worker pts/2")}


@pytest.mark.parametrize("provider, seen, expected", [
    ("coder", "idle", ["work"]), ("coder", "login", []), ("coder", "refused", []), ("coder", "cut", []),
    ("coder", "timeout", []), ("coder", "ssh", []),
    ("scaleway", "idle", ["work"]), ("scaleway", "login", []), ("scaleway", "refused", ["work"]),
    ("scaleway", "cut", ["work"]), ("scaleway", "timeout", ["work"]), ("scaleway", "ssh", ["work"]),
])
def test_only_a_coder_box_needs_proof_that_nobody_works_there(monkeypatch, provider, seen, expected):
    def call(*args, **kw):
        if seen in ANSWERS:
            raise ANSWERS[seen]
        return {"rows": [], "active_ago": None}

    def who(argv, **kw):
        if seen == "timeout":
            raise subprocess.TimeoutExpired(argv, 1)
        if provider == "coder" and seen in ("idle", "login"):
            return done("1 0 ? systemd" if seen == "idle" else "10 1 pts/0 zsh")
        return WHO.get(seen, done())
    monkeypatch.setattr(remote, "call", call)
    monkeypatch.setattr(box, "address", lambda *args: "192.0.2.1")
    stopped = []
    keeper = box.Keeper(stopper=lambda item: stopped.append(item.node), logins=lambda item: box.ssh_logins(item, run=who),
                        extender=lambda item: None)
    keeper._work([box.Box("work", provider, "vm", "")], [])
    assert stopped == expected
