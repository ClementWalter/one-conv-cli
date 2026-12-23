"""`live spawn --on NODE`: the machine made ready, the commit sent, the agent started there and recorded here."""

import json
import subprocess

import pytest
from click.testing import CliRunner

from one_conv.live import box, box_create, nodes, remote, router, spawn, spawn_remote
from one_conv.live.cli import build_live_group
from one_conv.live.model import LiveSession

SENDER = LiveSession("claude", "c1")
COMMIT = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
REGISTERED = {"node": "box-1", "address": "box-1/claude:new", "state": "registered", "screen": ""}


class World:
    """The other machines: what was asked of them, and what they answer."""

    def __init__(self):
        self.asked, self.prepared, self.answers, self.dirty, self.ready = [], [], {}, 0, {}

    def call(self, node, kind, timeout=60, **fields):
        self.asked.append((node, kind, fields))
        answer = self.answers.get((node, kind), REGISTERED if kind == "agent-start" else {})
        if isinstance(answer, Exception):
            raise answer
        return answer

    def prepare(self, machines, cwd, create, harnesses, say):
        self.prepared.append((list(machines), create, harnesses))
        return {node: self.ready.get(node, f"/srv/code/{node}/repo") for node in machines}

    def starts(self):
        return [fields for _, kind, fields in self.asked if kind == "agent-start"]


@pytest.fixture
def world(monkeypatch):
    """This machine as node `mac`, in a repository at COMMIT, with a session that runs the command."""
    result = World()
    monkeypatch.setattr(router, "node_name", lambda: "mac")
    monkeypatch.setattr(router, "whoami", lambda: SENDER)
    monkeypatch.setattr(router, "list_all", lambda harness=None: [])
    monkeypatch.setattr(remote, "call", result.call)
    monkeypatch.setattr(spawn_remote, "prepare", result.prepare)
    monkeypatch.setattr(spawn_remote, "commit_of", lambda cwd: (COMMIT, result.dirty))
    monkeypatch.setattr(spawn_remote, "plan", lambda node, create: f"{node} is on the relay")
    return result


@pytest.fixture
def unaccepted(monkeypatch):
    """Every machine answers that its user never accepted the mode asked for; `asked` records who was asked how."""
    asked = []

    def answer(node, harness, args, mode, create=False, ask=True):
        asked.append((node, harness, mode, create, ask))
        return f"never allowed on {node}"
    monkeypatch.setattr(spawn_remote, "unaccepted_mode", answer)
    return asked


def test_an_agent_that_would_wait_for_a_person_on_its_machine_is_refused(world, unaccepted, tmp_path):
    assert spawn_on(tmp_path, "--mode", "yolo").output == "Error: never allowed on box-1\n"


def test_a_machine_is_not_readied_for_an_agent_that_would_wait_for_a_person(world, unaccepted, tmp_path):
    spawn_on(tmp_path, "--mode", "yolo")
    assert (world.prepared, world.asked) == ([], [])


def test_the_machine_is_asked_for_the_start_as_it_would_be_made(world, unaccepted, tmp_path):
    spawn_on(tmp_path, "--mode", "yolo", "--create")
    assert unaccepted == [("box-1", "claude", "yolo", True, True)]


def test_a_preview_of_a_start_elsewhere_asks_no_machine(world, unaccepted, tmp_path):
    spawn_on(tmp_path, "--mode", "yolo", yes=False)
    assert unaccepted == [("box-1", "claude", "yolo", False, False)]


def spawn_on(tmp_path, *options, node="box-1", yes=True):
    return CliRunner().invoke(build_live_group(["one-conv"]), [
        "spawn", "claude", "--cwd", str(tmp_path), "--brief", "review", "--on", node, *(["--yes"] if yes else []), *options])


def test_a_preview_names_the_machine_and_the_commit_the_agent_gets(world, tmp_path):
    assert "would start claude on box-1 in tmux session claude-" in spawn_on(tmp_path, yes=False).output.split(COMMIT[:12])[0]


def test_a_preview_says_what_happens_to_the_machine_first(world, tmp_path):
    assert "\n  box-1 is on the relay\n" in spawn_on(tmp_path, yes=False).output


def test_a_preview_touches_no_machine(world, tmp_path):
    spawn_on(tmp_path, yes=False)
    assert (world.asked, world.prepared) == ([], [])


def test_a_preview_counts_the_files_that_stay_behind(world, tmp_path):
    world.dirty = 2
    assert "2 uncommitted files stay on this machine" in spawn_on(tmp_path, yes=False).output


def test_the_agent_starts_in_the_folder_its_machine_checked_the_commit_out_in(world, tmp_path):
    spawn_on(tmp_path)
    assert world.starts()[0]["cwd"] == "/srv/code/box-1/repo"


def test_the_brief_tells_the_agent_an_address_it_can_answer_from_its_machine(world, tmp_path):
    spawn_on(tmp_path)
    assert world.starts()[0]["brief"].startswith("You were started by mac/claude:c1 with `one-conv live spawn`.")


def test_the_agent_is_recorded_there_as_started_by_this_machines_session(world, tmp_path):
    spawn_on(tmp_path)
    assert world.starts()[0]["by"] == "mac/claude:c1"


def test_harness_arguments_travel_with_the_start(world, tmp_path):
    spawn_on(tmp_path, "--mode", "yolo", "--", "--model", "opus")
    assert (world.starts()[0]["args"], world.starts()[0]["mode"]) == (["--model", "opus"], "yolo")


@pytest.mark.parametrize(("options", "mode"), [((), "yolo"), (("--mode", "auto"), "auto"), (("--mode", "ask"), "ask")],
                         ids=["default", "auto", "ask"])
def test_an_agent_on_another_machine_runs_without_prompts_unless_told_otherwise(world, tmp_path, options, mode):
    spawn_on(tmp_path, *options)
    assert world.starts()[0]["mode"] == mode


def test_an_agent_on_this_machine_keeps_its_harness_settings(world, tmp_path):
    preview = CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "claude", "--cwd", str(tmp_path), "--brief", "review"])
    assert "--dangerously-skip-permissions" not in preview.output and preview.exit_code == 0


def test_the_machine_is_made_ready_for_the_harness_before_the_start(world, tmp_path):
    spawn_on(tmp_path)
    assert world.prepared == [(["box-1"], False, {"box-1": "claude"})]


def test_create_rents_the_machine(world, tmp_path):
    spawn_on(tmp_path, "--create")
    assert world.prepared[0][1] is True


def test_the_result_is_the_address_every_machine_can_write_to(world, tmp_path):
    assert spawn_on(tmp_path).output.startswith("started box-1/claude:new on box-1 in /srv/code/box-1/repo")


def test_json_names_the_machine(world, tmp_path):
    result = json.loads(spawn_on(tmp_path, "--json").output)
    assert (result["address"], result["node"], result["cwd"]) == ("box-1/claude:new", "box-1", "/srv/code/box-1/repo")


def test_the_agent_is_recorded_here_under_its_machine(world, tmp_path):
    spawn_on(tmp_path, "--session", "reviewer")
    assert spawn.load_registry()["box-1:reviewer"].address == "box-1/claude:new"


def test_a_hire_onto_another_machine_joins_the_hirers_swarm(world, tmp_path):
    spawn.record(spawn.Spawned("swarm-ab12cd-1-claude", "claude", "/w", "claude:c1", swarm="ab12cd"))
    spawn_on(tmp_path)
    assert world.starts()[0]["swarm"] == "ab12cd"


def test_a_machine_that_is_not_ready_gets_no_agent(world, tmp_path):
    world.ready["box-1"] = box.BoxError("box-1 is not ready:\nclaude: no login")
    spawn_on(tmp_path)
    assert world.starts() == []


def test_a_machine_that_is_not_ready_is_an_error_with_its_reason(world, tmp_path):
    world.ready["box-1"] = box.BoxError("box-1 is not ready:\nclaude: no login")
    result = spawn_on(tmp_path)
    assert (result.exit_code, "claude: no login" in result.output) == (1, True)


def test_a_refusal_of_the_machine_is_the_error(world, tmp_path):
    world.answers[("box-1", "agent-start")] = remote.Refused("claude has no login on box-1: log it in with `claude auth login`")
    assert "claude has no login on box-1" in spawn_on(tmp_path).output


def test_an_agent_that_did_not_register_shows_its_screen(world, tmp_path):
    world.answers[("box-1", "agent-start")] = {**REGISTERED, "address": "", "state": "running", "screen": "Trust this folder?"}
    assert "Trust this folder?" in spawn_on(tmp_path).output


def test_an_agent_that_did_not_register_can_be_stopped_by_the_name_shown(world, tmp_path):
    world.answers[("box-1", "agent-start")] = {**REGISTERED, "address": "", "state": "running", "screen": ""}
    assert "one-conv live stop box-1:reviewer --yes" in spawn_on(tmp_path, "--session", "reviewer").output


def test_a_start_without_an_answer_says_the_agent_may_run(world, tmp_path):
    world.answers[("box-1", "agent-start")] = remote.Unreachable("box-1 did not answer within 165s")
    assert "The agent may run there: it stays recorded as box-1:reviewer" in spawn_on(tmp_path, "--session", "reviewer").output


def test_on_this_machine_itself_starts_the_agent_here(world, tmp_path, monkeypatch):
    here = []
    monkeypatch.setattr(spawn, "start_agent", lambda *a, **kw: here.append(a) or (
        spawn.Spawned("claude-x", "claude", str(tmp_path)), LiveSession("claude", "new")))
    spawn_on(tmp_path, node="mac")
    assert (len(here), world.asked) == (1, [])


@pytest.mark.parametrize("arguments", [["--create"], ["--on", "Not A Node"], ["--on", "box-1", "--session", "a:b"]],
                         ids=["create-without-a-machine", "no-machine-name", "session-name-tmux-refuses"])
def test_a_command_that_cannot_mean_anything_is_a_usage_error(world, tmp_path, arguments):
    result = CliRunner().invoke(build_live_group(["one-conv"]), ["spawn", "claude", "--cwd", str(tmp_path), "--brief", "b",
                                                                 *arguments])
    assert result.exit_code == 2


def test_another_machine_needs_the_relay(world, tmp_path, monkeypatch):
    monkeypatch.setattr(router, "node_name", lambda: None)
    assert "--on needs the relay" in spawn_on(tmp_path).output


def test_a_folder_outside_git_cannot_be_sent(world, tmp_path, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(router, "node_name", lambda: "mac")
    assert "is not in a git repository with a commit" in spawn_on(tmp_path, yes=False).output


# --- what the command builds on ---


def test_two_agents_of_one_folder_get_two_session_names():
    assert spawn_remote.session_name("claude", "/w/api") != spawn_remote.session_name("claude", "/w/api")


def test_a_session_name_starts_like_the_one_this_machine_would_give():
    assert spawn_remote.session_name("claude", "/w/api").startswith("claude-api-")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository with one commit, made by a git that reads no configuration of this machine."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(name, "test")
    folder = tmp_path / "project"
    folder.mkdir()

    def git(*args):
        return subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    (folder / "a.txt").write_text("a")
    git("add", "a.txt")
    git("commit", "-q", "-m", "first")
    return folder, git


def test_commit_of_is_the_commit_checked_out(repo):
    folder, git = repo
    assert spawn_remote.commit_of(str(folder))[0] == git("rev-parse", "HEAD")


def test_commit_of_counts_changed_and_new_files(repo):
    folder, _ = repo
    (folder / "a.txt").write_text("changed")
    (folder / "new.txt").write_text("new")
    assert spawn_remote.commit_of(str(folder))[1] == 2


def test_commit_of_refuses_a_repository_without_a_commit(tmp_path):
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    with pytest.raises(ValueError, match="not in a git repository with a commit"):
        spawn_remote.commit_of(str(tmp_path))


@pytest.fixture
def machines(monkeypatch):
    """A relay that lists `online` and `silent`; this machine has no Coder login and no box of its own."""
    monkeypatch.setattr(box_create, "relay", lambda: None)
    monkeypatch.setattr(nodes, "listed", lambda client: [{"node": "online", "online": True}, {"node": "silent", "online": False}])
    monkeypatch.setattr(box_create, "logged_in", lambda: False)
    monkeypatch.setattr(remote, "broker", lambda node="": (_ for _ in ()).throw(remote.Refused("no online broker")))


def test_plan_takes_a_machine_that_answers_as_it_is(machines):
    assert spawn_remote.plan("online", False) == "online is on the relay"


def test_plan_says_a_silent_machine_is_powered_on_first(machines):
    assert "would power it on first" in spawn_remote.plan("silent", False)


def test_plan_powers_on_a_box_of_this_machine(machines, monkeypatch):
    monkeypatch.setattr(box, "load", lambda: {"mine": object()})
    assert spawn_remote.plan("mine", False) == "mine is a box of this machine: powered on first if it is off"


def test_plan_refuses_an_unknown_machine_without_create(machines):
    with pytest.raises(box.BoxError, match="rent it with --create"):
        spawn_remote.plan("new-box", False)


def test_plan_rents_with_this_machines_login(machines, monkeypatch):
    monkeypatch.setattr(box_create, "logged_in", lambda: True)
    assert "would rent new-box first, a new VM, with this machine's Coder login" in spawn_remote.plan("new-box", True)


def test_plan_names_the_machine_that_would_rent_for_this_one(machines, monkeypatch):
    monkeypatch.setattr(remote, "broker", lambda node="": "laptop")
    assert "would rent new-box first, a new VM, through laptop, which holds the Coder login" in spawn_remote.plan("new-box", True)


def test_plan_says_when_nothing_can_rent(machines):
    with pytest.raises(box.BoxError, match="no VM can be rented"):
        spawn_remote.plan("new-box", True)


@pytest.fixture
def readying(monkeypatch):
    """Records the machines made ready and the commits sent; `box-bad` cannot be made ready."""
    calls = []

    def ready(node, create_it=False, say=None, cwd="", harness=""):
        calls.append(("ready", node, create_it, harness))
        if node == "box-bad":
            raise box.BoxError("box-bad is not ready")
    monkeypatch.setattr(box_create, "ready", ready)
    monkeypatch.setattr(remote, "send_checkout", lambda node, cwd, name="": calls.append(("sent", node)) or f"/there/{node}")
    return calls


def test_prepare_returns_the_folder_of_each_machine(readying):
    assert spawn_remote.prepare(["box-1", "box-2"], "/w", False, {}, print) == {"box-1": "/there/box-1", "box-2": "/there/box-2"}


def test_prepare_makes_a_machine_ready_for_its_harness(readying):
    spawn_remote.prepare(["box-1"], "/w", True, {"box-1": "codex"}, print)
    assert readying[0] == ("ready", "box-1", True, "codex")


def test_prepare_returns_what_stopped_a_machine_and_goes_on_with_the_others(readying):
    result = spawn_remote.prepare(["box-bad", "box-2"], "/w", False, {}, print)
    assert (str(result["box-bad"]), result["box-2"]) == ("box-bad is not ready", "/there/box-2")


def test_prepare_sends_no_commit_to_a_machine_that_is_not_ready(readying):
    spawn_remote.prepare(["box-bad"], "/w", False, {}, print)
    assert ("sent", "box-bad") not in readying


def test_a_reply_path_can_carry_the_senders_address_as_another_machine_writes_it():
    assert "tool to `mac/claude:c1`" in spawn.with_reply_path("brief", SENDER, "mac/claude:c1")


@pytest.mark.parametrize("harness", sorted(box_create.LOGINS))
def test_the_variables_a_box_is_given_are_the_ones_a_refused_login_names(harness):
    assert box_create.LOGINS[harness][2] == spawn.LOGIN_VARIABLES[harness]
