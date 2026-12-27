"""Who takes over from an agent out of credit, what it is told, and where its predecessor's messages go."""

import json
from types import SimpleNamespace

import pytest

from one_conv.live import bridge, relief, remote, router, spawn, spawn_remote, subs, swarm
from one_conv.live.model import LiveSession

OLD = "11111111-1111-4111-8111-111111111111"
NEW = "22222222-2222-4222-8222-222222222222"
FACTS = relief.Facts("ab12cd", initiator="claude:boss")


def member(harness, model=""):
    return swarm.Member(harness, model)


def sub(harness, state=subs.OK, account="", windows=()):
    return subs.Sub(harness, state, account, windows=windows)


def old(model=""):
    return spawn.Spawned("swarm-ab12cd-2-codex", "codex", "/w", f"codex:{OLD}", "claude:boss", 1.0, swarm="ab12cd", model=model)


ALL = [member("codex"), member("claude"), member("agy")]


@pytest.mark.parametrize(("known", "names"), [
    ([sub("codex", subs.OUT), sub("claude"), sub("agy")], ["claude", "agy"]),
    ([sub("codex", subs.OUT), sub("claude", subs.LOW), sub("agy")], ["agy", "claude"]),
    ([sub("codex", subs.OUT), sub("claude", subs.OUT), sub("agy")], ["agy"]),
    ([sub("codex", subs.OUT), sub("claude", subs.SIGNED_OUT)], []),
    ([sub("codex", subs.OUT), sub("claude", subs.UNKNOWN)], ["claude"]),
    ([sub("codex", subs.OUT, "acct"), sub("claude", subs.OK, "acct"), sub("agy")], ["agy"]),
], ids=["in the order given", "nearly out goes last", "out", "no login or not installed", "nothing known", "same account"])
def test_who_may_take_over(known, names):
    assert [found.harness for found in relief.ranked(old(), ALL, known)] == names


def test_another_model_of_the_same_subscription_serves_when_only_the_model_is_out():
    assert relief.ranked(old("big"), [member("codex", "small")], [sub("codex")], model_only=True) == [member("codex", "small")]


def test_the_same_harness_never_takes_over_from_an_empty_subscription():
    assert relief.ranked(old("big"), [member("codex", "small")], [sub("codex")]) == []


OUT_HERE = {"": [sub("codex", subs.OUT), sub("claude"), sub("agy")]}


def test_a_swarm_starts_another_harness_for_a_member_without_credit():
    assert relief.staffed([member("codex")], OUT_HERE, [member("agy")], chosen=True)[0] == [member("agy")]


def test_a_member_nobody_asked_for_is_left_out():
    assert relief.staffed(ALL, OUT_HERE, None, chosen=False)[0] == [member("claude"), member("agy")]


def test_a_member_nobody_can_replace_stays():
    assert relief.staffed([member("codex")], OUT_HERE, [], chosen=True)[0] == [member("codex")]


def test_a_replacement_runs_on_the_machine_of_the_member():
    known = {"box-1": OUT_HERE[""]}
    assert relief.staffed([swarm.Member("codex", "", "box-1")], known, None, chosen=True)[0] == [swarm.Member("claude", "", "box-1")]


def test_a_machine_that_did_not_answer_changes_nothing():
    assert relief.staffed([swarm.Member("codex", "", "box-1")], {}, None, chosen=True) == ([swarm.Member("codex", "", "box-1")], [])


def test_a_change_of_staff_is_said():
    assert relief.staffed([member("codex")], OUT_HERE, None, True)[1] == ["claude starts instead of codex (codex: out of credit)"]


def test_without_a_choice_the_lineup_comes_before_the_other_harnesses():
    rows = [spawn.Spawned("b", "agy", "/w", started=2.0), spawn.Spawned("a", "claude", "/w", started=1.0, model="opus")]
    assert relief.default_backups(rows)[:2] == [member("claude", "opus"), member("agy")]


# --- the successor on the same machine --------------------------------------------------------------


@pytest.fixture
def machine(monkeypatch):
    """codex is out, claude and agy are not; `failing` harnesses do not start, `started` holds (harness, brief, cwd, tmux)."""
    class Machine:
        def __init__(self):
            self.failing, self.started, self.stopped = {}, [], []

        def launch(self, harness, text, cwd, args, mode):
            return SimpleNamespace(argv=[harness], text=text)

        def start(self, harness, command, cwd, name, timeout, by="", swarm_id="", **_):
            if harness in self.failing:
                raise self.failing[harness]
            self.started.append((harness, command.text, cwd, name))
            row = spawn.Spawned(name, harness, cwd, f"{harness}:{NEW}", by, 9.0, swarm=swarm_id)
            spawn.record(row)
            return row, None
    result = Machine()
    spawn.record(old())
    monkeypatch.setattr(subs, "here", lambda *a, **kw: [sub("codex", subs.OUT), sub("claude"), sub("agy")])
    monkeypatch.setattr(spawn, "launch", result.launch)
    monkeypatch.setattr(spawn, "start_agent", result.start)
    monkeypatch.setattr(spawn, "unaccepted_mode", lambda harness, flags: "")
    monkeypatch.setattr(spawn, "stop", lambda row: result.stopped.append(row.tmux) or True)
    monkeypatch.setattr(spawn_remote, "own_node", lambda: "")
    monkeypatch.setattr(relief, "first_prompt", lambda address: "port the parser")
    return result


def relieve(**kw):
    return relief.relieve(old(), FACTS, ALL, "yolo", **kw)


def test_the_successor_works_in_the_same_folder(machine):
    relieve()
    assert (machine.started[0][0], machine.started[0][2]) == ("claude", "/w")


def test_the_successor_is_named_after_its_predecessor(machine):
    assert relieve().tmux == "swarm-ab12cd-2-codex-by-claude"


def test_the_successor_gets_the_brief_of_its_predecessor(machine):
    relieve()
    assert machine.started[0][1].endswith("port the parser")


def test_the_successor_is_told_which_conversation_to_read(machine):
    relieve()
    assert f"one-conv local thread codex:{OLD}" in machine.started[0][1]


def test_a_successor_is_told_which_tool_to_read_with(machine):
    relieve()
    assert f'read_conversation(query="codex:{OLD}", namespace="local"' in machine.started[0][1]


def test_the_tool_that_needs_no_approval_comes_before_the_command(machine):
    relieve()
    text = machine.started[0][1]
    assert text.index("read_conversation(") < text.index("one-conv local thread")


def test_the_successor_reads_the_board_with_the_tool(machine):
    relieve()
    assert 'board_read(topic="swarm-ab12cd")' in machine.started[0][1]


def test_the_successor_of_a_lead_is_told_to_lead(machine):
    relief.relieve(old(), relief.Facts("ab12cd", True, "claude:boss"), ALL, "yolo")
    assert "the final report to claude:boss" in machine.started[0][1]


def test_both_sides_of_a_relief_are_recorded(machine):
    relieve()
    rows = spawn.load_registry()
    assert (rows["swarm-ab12cd-2-codex"].relieved_by, rows["swarm-ab12cd-2-codex-by-claude"].relieves) == (f"claude:{NEW}", f"codex:{OLD}")


def test_a_harness_that_does_not_start_leaves_the_work_to_the_next(machine):
    machine.failing["claude"] = RuntimeError("no login")
    assert relieve().harness == "agy"


def test_nobody_able_to_take_over_is_said_with_the_reasons(machine):
    machine.failing = {"claude": RuntimeError("no login"), "agy": RuntimeError("no trust")}
    with pytest.raises(relief.NoRelief, match="codex: out of credit; claude: no login; agy: no trust"):
        relieve()


def test_a_reinstated_member_gets_its_messages_again(machine):
    relieve()
    relief.reinstate(old())
    assert spawn.heir(f"codex:{OLD}") == f"codex:{OLD}"


def test_the_first_prompt_is_read_past_what_the_harness_adds(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    texts = ["<environment>cwd</environment>", "port the parser", "later"]
    path.write_text("".join(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n" for text in texts))
    monkeypatch.setattr(relief.spent, "transcript", lambda address: path)
    assert relief.first_prompt(f"claude:{OLD}") == "port the parser"


# --- requests from the watcher's machine ------------------------------------------------------------


def test_another_machine_can_ask_for_a_relief(machine):
    request = {"swarm": "ab12cd", "backups": ["agy"], "mode": "yolo"}
    assert relief.handle(request, old())["tmux"] == "swarm-ab12cd-2-codex-by-agy"


def test_another_machine_can_reinstate(machine):
    relieve()
    relief.handle({"reinstate": True}, old())
    assert spawn.load_registry()["swarm-ab12cd-2-codex"].relieved_by == ""


def test_a_member_elsewhere_is_relieved_by_its_own_machine(machine, monkeypatch):
    asked = []

    def call(node, kind, **fields):
        asked.append((node, kind, fields["tmux"], fields["backups"]))
        return {"tmux": "m-by-agy", "started": 9.0, "harness": "agy", "cwd": "/w", "address": f"box-1/agy:{NEW}"}
    monkeypatch.setattr(remote, "call", call)
    monkeypatch.setattr(spawn_remote, "own_node", lambda: "mac")
    row = spawn.Spawned("box-1:m", "codex", "/w", f"box-1/codex:{OLD}", started=1.0, swarm="ab12cd")
    relief.anywhere(row, FACTS, [member("agy", "pro")], "yolo", 0.0, False)
    assert asked == [("box-1", "agent-relieve", "m", ["agy:pro"])]


def test_a_member_without_a_spare_subscription_and_without_a_relay_is_not_relieved(machine, monkeypatch):
    machine.failing = {"claude": RuntimeError("no login"), "agy": RuntimeError("no trust")}
    with pytest.raises(remote.Refused, match="nobody on this machine can take over"):
        relief.anywhere(old(), FACTS, ALL, "yolo", 0.0, False)


# --- messages to the predecessor --------------------------------------------------------------------


@pytest.fixture
def relieved(machine, monkeypatch):
    """codex handed over to claude; both still run."""
    relieve()
    rows = [LiveSession("codex", OLD), LiveSession("claude", NEW)]
    monkeypatch.setattr(router, "list_all", lambda harness=None: [row for row in rows if harness in (None, row.harness)])


def test_a_message_reaches_whoever_has_the_work(relieved):
    assert router._receiver(f"codex:{OLD}", None).address == f"claude:{NEW}"


def test_the_successor_can_still_write_to_its_predecessor(relieved):
    assert router._receiver(f"codex:{OLD}", LiveSession("claude", NEW)).address == f"codex:{OLD}"


def test_a_message_from_another_machine_reaches_whoever_has_the_work(relieved, monkeypatch):
    reached = []
    monkeypatch.setattr(spawn, "heir", lambda target: reached.append(target) or f"box-2/claude:{NEW}")
    monkeypatch.setattr(router, "send", lambda target, *a, **kw: {"status": f"sent to {target}"})
    item = {"id": "a" * 32, "to": f"codex:{OLD}", "from": f"box-1/claude:{NEW}", "text": "hi"}
    assert bridge.deliver_inbound(item) == ("accepted", f"passed on to box-2/claude:{NEW}: sent to box-2/claude:{NEW}")
