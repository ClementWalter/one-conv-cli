"""Requests to a managed box or to the relay node that holds its Coder login."""

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import hubclient, nodes
from .hub import NODE, RESULT_LIMIT
from .model import parse_address

ACCEPT_KEY = "accept_boxes"
BROKER = {"box-probe", "box-list", "box-create", "box-status", "box-start", "box-stop", "box-delete",
          "box-repair", "box-upgrade"}
AGENT = {"agent-start", "agent-stop", "agent-screen", "agent-press", "agent-check", "agents", "agent-pause", "agent-resume",
         "agent-relieve", "subscriptions", "harness-install"}
CODE = {"code-has", "code-put", "code-finish", "code-cancel", "code-fetch"}
CHECK = {"check-room", "check-start", "check-status", "check-stop"}
KINDS = BROKER | AGENT | CODE | CHECK | {"box-check"}


class Unreachable(RuntimeError):
    """No definitive answer. A session on the other machine may still be running."""


class Gone(Unreachable):
    """The relay confirms this node no longer has a token."""


class Refused(RuntimeError):
    """The operation was declined."""


def checkout_path(commit: str, name: str = "one-conv-cli") -> str:
    """A box-relative path unique to the commit, so one caller cannot move another's HEAD."""
    if not re.fullmatch(r"[a-f0-9]{40}", commit) or not re.fullmatch(r"[\w.-][\w .-]{0,199}", name) or name in (".", ".."):
        raise Refused("invalid repository name or commit")
    return f"Documents/{commit}/{name}"


def _relay() -> hubclient.HubClient:
    try:
        hub = hubclient.configured()
    except hubclient.HubRefused as error:
        raise Refused(str(error)) from None
    if not hub:
        raise Unreachable("no relay configured: join one with `one-conv live join`")
    return hub


def call(node: str, kind: str, timeout: float = 60, *, _sleep=time.sleep, **fields) -> dict:
    """Ask one bridge. The relay authenticates the sending node even outside an agent session."""
    from . import provision, teleport

    if not NODE.fullmatch(node) or node == "user" or kind not in KINDS:
        raise Refused(f"invalid node or request kind: {node!r}, {kind!r}")
    hub = _relay()
    request = {**fields, "kind": kind, "ttl": min(timeout, provision.REQUEST_TTL)}
    if hub.node == node:
        from . import bridge
        return _dispatch(request, f"{node}/unknown", node, bridge.settings())
    try:
        ident = teleport.post_request(hub, node, "unknown", request, _sleep)
        outcome, result = teleport.wait_answer(hub, node, ident, timeout, _sleep)
    except (teleport.TeleportError, hubclient.HubRefused) as error:
        try:
            missing = all(row["node"] != node for row in nodes.listed(hub))
        except (hubclient.HubUnavailable, hubclient.HubRefused):
            raise Unreachable(str(error)) from None
        if missing:
            raise Gone(f"{node} is no longer on the relay") from None
        if isinstance(error, teleport.NoAnswer):
            raise Unreachable(str(error)) from None
        raise Refused(str(error)) from None
    if outcome == "unconfirmed":
        raise Unreachable(f"{node} could not confirm {kind}")
    if outcome != "accepted":
        raise Refused(result.get("error") or f"{node} refused {kind}")
    return result


def broker(node: str = "") -> str:
    """Find an online Coder broker, optionally one managing a particular box."""
    hub = _relay()
    try:
        online = [row["node"] for row in nodes.listed(hub) if row.get("online") and row["node"] != hub.node]
    except (hubclient.HubUnavailable, hubclient.HubRefused) as error:
        raise Unreachable(str(error)) from None

    # A busy broker can take a full request interval. Stop polling the other machines as soon as one answers.
    found = threading.Event()

    def pause(seconds: float) -> None:
        if found.wait(seconds):
            raise Unreachable("another broker answered")

    def accepts(candidate: str) -> bool:
        if found.is_set():
            return False
        try:
            answer = call(candidate, "box-probe", timeout=60, _sleep=pause)
        except (Unreachable, Refused):
            return False
        return "boxes" in answer and (not node or node in answer["boxes"])

    # A stopped bridge can still have an online lease. All such leases must time out in one round.
    with ThreadPoolExecutor(max_workers=max(1, len(online))) as pool:
        probes = {pool.submit(accepts, candidate): candidate for candidate in online}
        for probe in as_completed(probes):
            if probe.result():
                found.set()
                return probes[probe]
    target = f" managing {node}" if node else ""
    raise Refused(f"no online broker{target}: run `one-conv live serve --accept-boxes` on a machine logged into Coder")


def send_checkout(node: str, cwd: str, name: str = "") -> str:
    """A remote working tree at the caller's commit, including nested submodules."""
    from . import code
    if node == _relay().node:
        return str(code._root(cwd))
    return code.send(node, cwd, checkout=True, name=name)["dir"]


def _dispatch(request: dict, sender: str, node: str, settings: dict) -> dict:
    from . import box, box_create

    kind = request["kind"]
    if kind == "box-probe":
        # A saved opt-in can outlive the login. Let another broker answer in that case.
        if not box_create.logged_in():
            raise Refused(f"{node} needs a Coder login: run `coder login` there")
        return {"boxes": [name for name, item in box.load().items() if item.provider == "coder"]}
    if kind in BROKER:
        return box_create.handle_remote(request, sender)
    if kind in AGENT:
        from . import spawn_remote
        return spawn_remote.handle(request, sender)
    if kind in CHECK:
        from . import check_remote
        return check_remote.handle(request, sender)
    if kind == "box-check":
        from . import box_check
        try:
            return box_check.on_box(request, node, settings)
        except box_check.CheckError as error:
            raise Refused(str(error)) from None
    from . import code
    return code.handle(request, sender)


def handle(item: dict, request: dict, node: str, settings: dict, now=time.time) -> tuple[str, dict]:
    """Only the relay's delivery identifies the caller. A share grants no bridge access."""
    from . import box, provision

    sender = str(item.get("from") or "")
    source, _, local = sender.partition("/")
    if (item.get("kind") == "guest" or item.get("mode") != "request" or item.get("to") != "bridge"
            or not NODE.fullmatch(source) or (local not in ("user", "unknown") and not parse_address(local)[0])):
        return "refused", {"error": "only nodes on this relay may request box operations"}
    key = ACCEPT_KEY if request["kind"] in BROKER else provision.ACCEPT_KEY
    if settings.get(key) is not True:
        return "refused", {"error": f"{node} does not accept this request: run `one-conv live serve --{key.replace('_', '-')}` there"}
    created, ttl = item.get("created"), request.get("ttl", provision.REQUEST_TTL)
    if (not isinstance(created, (float, int)) or not isinstance(ttl, (float, int))
            or not now() - created < min(ttl, provision.REQUEST_TTL)):
        return "refused", {"error": f"request to {node} expired"}
    try:
        answer = _dispatch(request, sender, node, settings)
        if len(json.dumps(answer, ensure_ascii=False)) > RESULT_LIMIT:
            raise Refused("answer exceeds the relay's result limit")
    except (Refused, box.BoxError, ValueError) as error:
        return "refused", {"error": str(error)[:2000]}
    return "accepted", answer
