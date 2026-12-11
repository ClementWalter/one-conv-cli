"""Other nodes' sessions in `live ls`, `live names` and the MCP tool, and `live nodes` / `live nodes prune`, on a local relay.

Each machine is its own live dir (ONE_CONV_LIVE_DIR); the relay is the Python relay, or the
Worker with ONE_CONV_TEST_RELAY_WORKER=1.
"""

import asyncio
import json
import socket
import sqlite3
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from click.testing import CliRunner

uvicorn = pytest.importorskip("uvicorn")
pytest.importorskip("starlette")
from mcp import Client  # noqa: E402

from one_conv import mcp_server  # noqa: E402
from one_conv.live import bridge, names, nodes, router  # noqa: E402
from one_conv.live.cli import build_live_group  # noqa: E402
from one_conv.live.hub import Hub, application  # noqa: E402
from relay_worker import BACKENDS, local_database  # noqa: E402

NOW = 1_000_000.0


def live(*args):
    return CliRunner().invoke(build_live_group(["one-conv"]), list(args))


def call(url, path, token, method="GET", body=None):
    """(status, json) of one request; errors are returned, not raised."""
    data = json.dumps(body).encode() if body is not None else None
    request = Request(url + path, data=data, method=method, headers={"Authorization": f"Bearer {token}"})
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def invited(url, inviter, node):
    """NODE's token, joined through an invite INVITER made."""
    code = call(url, "/v1/invites", inviter, "POST", {"node": node})[1]["code"]
    return call(url, "/v1/join", None, "POST", {"code": code})[1]["token"]


def publish(url, token, *sessions):
    call(url, "/v1/sessions", token, "PUT", {"sessions": list(sessions)})


@pytest.fixture(params=BACKENDS)
def relay(request, tmp_path):
    """(state, URL) of a relay on loopback."""
    if request.param == "worker":
        state = request.getfixturevalue("relay_worker").hub()
        yield state, state.url
        return
    state = Hub(str(tmp_path / "relay.db"))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(application(state), log_level="error", access_log=False,
                                           timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    while not server.started:
        threading.Event().wait(0.02)
    yield state, f"http://127.0.0.1:{sock.getsockname()[1]}"
    server.should_exit = True
    thread.join(timeout=5)
    sock.close()


@pytest.fixture
def mesh(relay, tmp_path, monkeypatch):
    """This machine `mac` (bridge settings and hub.json), a bootstrap node `boot` and its invitees.

    `boot-live` publishes an online session; `boot-dead` joined and never polled. Returns
    (state, url, tokens by node).
    """
    state, url = relay
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ONE_CONV_LIVE_DIR", str(tmp_path / "mac"))
    for name in ("ONE_CONV_HUB_URL", "ONE_CONV_HUB_TOKEN", "ONE_CONV_HUB_NODE"):
        monkeypatch.delenv(name, raising=False)
    # No local harness sessions: `live ls` shows the relay's alone.
    monkeypatch.setattr(router, "ADAPTERS", {})
    tokens = {"mac": state.add_token("mac"), "boot": state.add_token("boot")}
    bridge.save_settings(url, "mac", 8789, tokens["mac"])
    (bridge.bridge_dir() / "hub.json").write_text(json.dumps({"url": url, "node": "mac", "token": tokens["mac"]}))
    tokens["boot-live"] = invited(url, tokens["boot"], "boot-live")
    tokens["boot-dead"] = invited(url, tokens["boot"], "boot-dead")
    publish(url, tokens["mac"], {"address": "claude:own"})
    publish(url, tokens["boot-live"], {"address": "claude:aaa", "name": "worker", "title": "remote work"},
            {"address": "codex:bbb"})
    return state, url, tokens


@pytest.fixture
def bootstrap(mesh, tmp_path):
    """A {hub, node, token} settings file acting as `boot`."""
    _, url, tokens = mesh
    path = tmp_path / "boot.json"
    path.write_text(json.dumps({"hub": url, "node": "boot", "token": tokens["boot"]}))
    return str(path)


# --- other nodes' sessions -----------------------------------------------------------------------

def test_another_nodes_online_session_is_listed(mesh):
    assert "boot-live/claude:aaa" in [row["address"] for row in router.remote_sessions()]


def test_this_nodes_own_publication_is_not_listed_again(mesh):
    assert "mac/claude:own" not in [row["address"] for row in router.remote_sessions()]


def test_a_remote_session_carries_its_name(mesh):
    assert [row["name"] for row in router.remote_sessions("claude")] == ["worker"]


def test_the_harness_filter_applies_to_remote_sessions(mesh):
    assert [row["address"] for row in router.remote_sessions("codex")] == ["boot-live/codex:bbb"]


def test_an_offline_remote_session_is_hidden(mesh):
    state, _, _ = mesh
    with sqlite3.connect(local_database(state)) as db:
        db.execute("UPDATE nodes SET seen = 0 WHERE node = 'boot-live'")
    assert router.remote_sessions() == []


def test_an_offline_remote_session_is_listed_on_request(mesh):
    state, _, _ = mesh
    with sqlite3.connect(local_database(state)) as db:
        db.execute("UPDATE nodes SET seen = 0 WHERE node = 'boot-live'")
    assert len(router.remote_sessions(offline=True)) == 2


def test_no_relay_lists_no_remote_session(tmp_path, monkeypatch):
    monkeypatch.setenv("ONE_CONV_LIVE_DIR", str(tmp_path / "alone"))
    for name in ("ONE_CONV_HUB_URL", "ONE_CONV_HUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    assert router.remote_sessions() == []


def test_live_ls_shows_the_remote_address(mesh):
    assert "boot-live/claude:aaa" in live("ls").stdout


def test_live_ls_shows_the_remote_name(mesh):
    assert "@worker remote work" in live("ls").stdout


def test_live_ls_says_a_remote_session_goes_through_the_relay(mesh):
    line = next(line for line in live("ls").stdout.splitlines() if line.startswith("boot-live/claude:aaa"))
    assert "relay, " in line


def test_live_ls_local_skips_the_relay(mesh):
    assert "boot-live" not in live("ls", "--local").output


def test_live_ls_json_marks_remote_sessions(mesh):
    assert {row["remote"] for row in json.loads(live("ls", "--json").stdout)} == {True}


def test_the_mcp_tool_lists_remote_sessions(mesh):
    async def listed():
        async with Client(mcp_server.create_server()) as client:
            return (await client.call_tool("list_live_sessions", {})).structured_content
    assert "boot-live/claude:aaa" in [row["address"] for row in asyncio.run(listed())["sessions"]]


# --- live names ----------------------------------------------------------------------------------

@pytest.fixture
def named(mesh):
    """`mesh` with a local session of this machine named `lead`."""
    names.set_name("lead", "claude:here", lambda address: False)
    return mesh


def test_live_names_lists_a_remote_name_with_its_full_address(named):
    assert "@worker  boot-live/claude:aaa  relay, " in live("names").stdout


def test_live_names_lists_local_names_first(named):
    assert [line.split()[0] for line in live("names").stdout.splitlines()[1:]] == ["@lead", "@worker"]


def test_live_names_skips_unnamed_remote_sessions(named):
    assert "codex:bbb" not in live("names").stdout


def test_live_names_local_skips_the_relay(named):
    assert "@worker" not in live("names", "--local").output


def test_live_names_json_marks_remote_names(named):
    assert [(row["name"], row["remote"]) for row in json.loads(live("names", "--json").stdout)] == [
        ("lead", False), ("worker", True)]


def test_live_names_hides_an_offline_nodes_names(named):
    state, _, _ = named
    with sqlite3.connect(local_database(state)) as db:
        db.execute("UPDATE nodes SET seen = 0 WHERE node = 'boot-live'")
    assert "@worker" not in live("names").stdout


def test_live_names_offline_lists_an_offline_nodes_names(named):
    state, _, _ = named
    with sqlite3.connect(local_database(state)) as db:
        db.execute("UPDATE nodes SET seen = 0 WHERE node = 'boot-live'")
    line = next(line for line in live("names", "--offline").stdout.splitlines() if line.startswith("@worker"))
    assert line.endswith(", offline")


# --- live nodes ----------------------------------------------------------------------------------

def test_live_nodes_names_each_inviter(mesh):
    line = next(line for line in live("nodes").stdout.splitlines() if line.startswith("boot-dead"))
    assert line.split()[-1] == "boot"


def test_live_nodes_says_who_is_online(mesh):
    line = next(line for line in live("nodes").stdout.splitlines() if line.startswith("boot-live"))
    assert line.split()[1] == "online"


def test_live_nodes_says_a_node_never_polled(mesh):
    line = next(line for line in live("nodes").stdout.splitlines() if line.startswith("boot-dead"))
    assert "never" in line


def test_live_nodes_json_is_the_relay_list(mesh):
    rows = json.loads(live("nodes", "ls", "--json").stdout)
    assert {row["node"] for row in rows} == {"mac", "boot", "boot-live", "boot-dead"}


# --- live nodes prune ----------------------------------------------------------------------------

def test_prune_without_a_selection_is_a_usage_error(mesh):
    assert live("nodes", "prune").exit_code == 2


def test_prune_of_an_unknown_node_fails(mesh):
    assert "no such node: ghost" in live("nodes", "prune", "ghost").output


def test_a_dry_run_lists_the_dead_invitee_for_revoking(bootstrap):
    out = live("nodes", "prune", "boot-dead", "--older-than", "0s", "--as-settings", bootstrap).stdout
    assert next(line for line in out.splitlines() if line.startswith("boot-dead")).endswith("revoke")


def test_a_dry_run_by_prefix_keeps_a_node_that_never_polled(bootstrap):
    out = live("nodes", "prune", "--prefix", "boot", "--older-than", "0s", "--as-settings", bootstrap).stdout
    assert next(line for line in out.splitlines() if line.startswith("boot-dead")).endswith("name it to revoke it")


def test_a_dry_run_keeps_the_online_invitee(bootstrap):
    out = live("nodes", "prune", "--prefix", "boot", "--older-than", "0s", "--as-settings", bootstrap).stdout
    assert next(line for line in out.splitlines() if line.startswith("boot-live")).endswith("keep: online")


def test_a_dry_run_keeps_the_bootstrap_node(bootstrap):
    out = live("nodes", "prune", "--prefix", "boot", "--older-than", "0s", "--as-settings", bootstrap).stdout
    assert next(line for line in out.splitlines() if line.startswith("boot ")).endswith("keep: it is the node acting")


def test_a_dry_run_revokes_nothing(mesh, bootstrap):
    _, url, tokens = mesh
    live("nodes", "prune", "boot-dead", "--older-than", "0s", "--as-settings", bootstrap)
    assert call(url, "/v1/whoami", tokens["boot-dead"])[0] == 200


def test_prune_yes_revokes_the_dead_invitee(mesh, bootstrap):
    _, url, tokens = mesh
    live("nodes", "prune", "boot-dead", "boot-live", "--older-than", "0s", "--as-settings", bootstrap, "--yes")
    assert call(url, "/v1/whoami", tokens["boot-dead"])[0] == 401


def test_prune_yes_leaves_the_online_invitee(mesh, bootstrap):
    _, url, tokens = mesh
    live("nodes", "prune", "boot-dead", "boot-live", "--older-than", "0s", "--as-settings", bootstrap, "--yes")
    assert call(url, "/v1/whoami", tokens["boot-live"])[0] == 200


def test_prune_as_this_machine_keeps_nodes_another_node_invited(mesh):
    out = live("nodes", "prune", "boot-dead", "--older-than", "0s").stdout
    assert out.splitlines()[-1].endswith("keep: invited by boot, not mac")


def test_a_node_silent_under_older_than_is_kept(bootstrap):
    out = live("nodes", "prune", "boot-dead", "--older-than", "1d", "--as-settings", bootstrap).stdout
    assert "keep: silent for" in out


# --- the plan, on its own -------------------------------------------------------------------------

def node(name, inviter="boot", seen=NOW - 7200, online=False):
    return {"node": name, "inviter": inviter, "seen": seen, "created": NOW - 9000, "online": online, "sessions": 0}


@pytest.mark.parametrize(("rows", "name", "reason"), [
    ([node("boot", inviter=None), node("boot-a")], "boot", "it is the node acting"),
    ([node("mac", inviter=None)], "mac", "it is this machine"),
    ([node("hub", inviter="boot"), node("leaf", inviter="hub")], "hub", "it invited other nodes"),
    ([node("boot-a", online=True)], "boot-a", "online"),
    ([node("boot-a", seen=None)], None, "it never polled: name it to revoke it"),
    ([node("boot-a", inviter="mac")], "boot-a", "invited by mac, not boot"),
    ([node("boot-a", inviter=None)], "boot-a", "invited by the operator, not boot"),
    ([node("boot-a", seen=NOW - 60)], "boot-a", "silent for 1m only"),
    ([node("boot-a")], "boot-a", ""),
], ids=["actor", "this machine", "bootstrap", "online", "never polled", "other inviter", "operator", "recent",
         "revoked"])
def test_plan_reason(rows, name, reason):
    # No name selects by prefix alone.
    choices = nodes.plan(rows, "boot", [name] if name else [], None if name else "boot-a", 3600, NOW, {"mac"})
    assert [choice.reason for choice in choices] == [reason]


def test_plan_revokes_a_named_node_that_never_polled():
    assert nodes.plan([node("boot-a", seen=None)], "boot", ["boot-a"], None, 3600, NOW, set())[0].revoke


@pytest.mark.parametrize(("seconds", "text"), [(5, "5s"), (90, "1m"), (7200, "2h"), (200000, "2d"), (-3, "0s")])
def test_age(seconds, text):
    assert nodes.age(seconds) == text
