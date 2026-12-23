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
#     "starlette==1.8.0",
#     "uvicorn==0.54.0",
#     "sqlalchemy==2.1.4",
#     "pydantic==2.12.5",
#     "httpx==0.28.1",
#     "numpy==2.5.4",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""`live box check` end to end: `mac` checks `cloud` with `spare` as its peer, over a local relay.

Three real bridges run, each with its own homes and tmux server. A thread restarts a killed bridge, as
systemd does on a box. No agent is logged in and no VM exists, so the login and restart rows must fail
while every row the bridges can prove is observed.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from one_conv.live import box_setup, service
from test_live_box_check import tmux_server
from test_live_teleport_e2e import executable, node_env, relay, until  # `relay` is a fixture

ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, str(ROOT / "one_conv_cli.py")]
__all__ = ["relay"]


class Supervised:
    """A bridge started again whenever it ends, until `stop`."""

    def __init__(self, hub: str, node: str, token: str, env: dict, log: Path):
        self.env, self.log, self.stopping = env, log, False
        self.command = [*CLI, "live", "serve", "--hub", hub, "--node", node, "--token-stdin", "--accept-teleport"]
        self.token, self.process = token, None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while not self.stopping:
            with self.log.open("a") as log:
                self.process = subprocess.Popen(self.command, env=self.env, stdin=subprocess.PIPE,
                                                stdout=subprocess.DEVNULL, stderr=log, text=True)
                self.process.stdin.write(self.token)
                self.process.stdin.close()
                self.process.wait()
            time.sleep(0.5)

    def stop(self) -> None:
        self.stopping = True
        self.process.terminate()
        self.thread.join(timeout=30)


@pytest.fixture(scope="module")
def checked(relay, tmp_path_factory):
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    root = tmp_path_factory.mktemp("check")
    # A tmux socket path has the length limit of any Unix socket.
    sockets = Path(tempfile.mkdtemp(prefix="oc-tmux-"))
    tools = root / "bin"
    executable(tools / "systemctl", f"""#!{sys.executable}
import os, sys
sys.stdout.write(f"MainPID={{os.getppid()}}\\nActiveState=active\\nUnitFileState=enabled\\n")
""")
    executable(tools / "loginctl", f"#!{sys.executable}\nimport sys\nsys.stdout.write('yes')\n")
    executable(tools / "ps", f"#!{sys.executable}\nimport sys\nsys.stdout.write('1 0 ? systemd')\n")
    executable(tools / "coder", f"""#!{sys.executable}
import json, sys
from pathlib import Path
if sys.argv[1] == "list":
    json.dump([dict(owner_name="test", name="cloud", latest_build=dict(status="running"))], sys.stdout)
elif sys.argv[1] == "stop":
    Path("stop-attempted").touch()
    sys.exit(1)
else:
    sys.exit(2)
""")
    path = f"{tools}{os.pathsep}{ROOT / 'one_conv' / 'live' / 'stub_bin'}{os.pathsep}{os.environ['PATH']}"
    envs, bridges, servers = {}, [], ExitStack()
    try:
        for node in ("mac", "cloud", "spare"):
            (sockets / node).mkdir()
            envs[node] = {**node_env(root / node, {"PATH": path, "TMUX_TMPDIR": str(sockets / node)}),
                          "ONE_CONV_ARCHIVE_SYNC_MINUTES": "0.05", "ONE_CONV_NO_UPDATE_CHECK": "1"}
            envs[node].pop("TMUX", None)
            home = root / node
            home.mkdir(exist_ok=True)
            envs[node].update(HOME=str(home), UV_CACHE_DIR=os.environ.get("UV_CACHE_DIR", str(Path.home() / ".cache/uv")))
            (home / ".bashrc").write_text(box_setup.BASHRC_MARK)
            unit = home / service.path().relative_to(Path.home())
            unit.parent.mkdir(parents=True, exist_ok=True)
            unit.touch()
            if node == "mac":
                registry = Path(envs[node]["ONE_CONV_LIVE_DIR"]) / "boxes.json"
                registry.parent.mkdir(parents=True, exist_ok=True)
                registry.write_text(json.dumps({key: dict(node=key, provider="coder", server=f"test/{key}", zone="")
                                                for key in ("cloud", "spare")}))
            servers.enter_context(tmux_server(envs[node]))
            bridges.append(Supervised(relay.url, node, relay.hub.add_token(node), envs[node], root / f"{node}.log"))
        for node, env in envs.items():
            until(lambda env=env: (Path(env["ONE_CONV_LIVE_DIR"]) / "bridge" / "hub.json").exists(), f"{node}'s bridge")
        folder = root / "plain"
        folder.mkdir()
        result = subprocess.run([*CLI, "live", "box", "check", "cloud", "--peer", "spare", "--harness", "claude",
                                 "--cwd", str(folder), "--json"], env=envs["mac"], cwd=root, capture_output=True, text=True,
                                timeout=300, check=False)
        if not result.stdout:
            pytest.fail(result.stderr + (root / "cloud.log").read_text()[-3000:])
        report = json.loads(result.stdout)
        yield SimpleNamespace(code=result.returncode, rows={row["name"]: row for row in report["rows"]}, envs=envs,
                              report=report)
    finally:
        for bridge in bridges:
            bridge.stop()
        servers.close()
        shutil.rmtree(sockets, ignore_errors=True)


@pytest.mark.parametrize("name", ["message caller -> box", "message box -> caller", "message box -> another box", "board",
                                  "transcripts", "bridge killed", "one-conv version"])
def test_a_row_the_bridges_can_prove_is_observed(checked, name):
    assert checked.rows[name]["state"] == "ok", checked.rows[name]


def test_an_unaccepted_mode_is_informational(checked):
    assert checked.rows["claude yolo mode"]["state"] == "info"


def test_an_agent_without_a_login_is_named(checked):
    assert checked.rows["claude login"]["state"] == "failed"


def test_a_vm_nobody_can_restart_is_named(checked):
    assert checked.rows["VM restarted"]["state"] == "failed"


@pytest.mark.skipif(sys.platform != "linux", reason="a boot id is required to attempt a stop")
def test_the_check_attempts_a_real_restart_before_reporting_failure(checked):
    assert (Path(checked.envs["mac"]["HOME"]).parent / "stop-attempted").is_file()


def test_a_box_with_a_failed_row_exits_1(checked):
    assert checked.code == 1


def test_the_peer_keeps_the_proof_of_the_exchange(checked):
    proof = json.loads((Path(checked.envs["spare"]["ONE_CONV_LIVE_DIR"]) / "box-proof.json").read_text())
    assert proof["message box -> another box"]["peer"] == "cloud"


@pytest.mark.parametrize("node", ["cloud", "spare"])
def test_no_test_session_is_left_on_a_box(checked, node):
    listed = subprocess.run(["tmux", "ls"], env=checked.envs[node], capture_output=True, text=True, check=False).stdout
    assert "check-stub" not in listed
