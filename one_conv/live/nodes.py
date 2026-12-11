"""Relay nodes: every machine holding a relay token, and which offline ones a node may prune.

GET /v1/nodes lists each node with the node that invited it and its last poll. A node may
revoke (DELETE /v1/nodes/<node>) only an offline node it invited, so a bootstrap node such as
`cloud`, which invites one node per Claude Code cloud session, prunes the ones left behind.
`plan` picks the nodes to revoke; the relay checks inviter and lease again on each revoke.
"""

from dataclasses import dataclass

from . import hubclient

# A node silent this long is dead rather than between polls (the relay's lease is 60 s).
DEFAULT_OLDER_THAN = "1h"


@dataclass(frozen=True)
class Choice:
    """One node a prune names; `reason` says why it is kept, and is empty when it is revoked."""

    node: dict
    reason: str = ""

    @property
    def revoke(self) -> bool:
        return not self.reason


def age(seconds: float) -> str:
    """`42s`, `5m`, `3h` or `2d`: the largest whole unit."""
    seconds = max(0, int(seconds))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def silent_for(node: dict, now: float) -> float:
    """Seconds since the node last polled, or since its token was made when it never did."""
    return now - (node.get("seen") or node.get("created") or 0)


def last_seen(node: dict, now: float) -> str:
    return f"{age(silent_for(node, now))} ago" if node.get("seen") else "never"


def listed(client: hubclient.HubClient) -> list[dict]:
    return client.request("GET", "/v1/nodes")["nodes"]


def revoke(client: hubclient.HubClient, node: str) -> dict:
    return client.request("DELETE", f"/v1/nodes/{node}")


def plan(nodes: list[dict], actor: str, names: list[str], prefix: str | None, older_than: float, now: float,
         keep: set[str]) -> list[Choice]:
    """The nodes NAMES or PREFIX select, each revoked or kept with the reason.

    Kept: the acting node, any node in `keep` (this machine), a node that invited a node
    still holding a token, a node that never polled unless NAMES names it (a bootstrap node
    such as `cloud` only invites, so it never polls), an online node, a node another node
    invited, and a node silent for less than `older_than` seconds.
    """
    inviters = {node["inviter"] for node in nodes if node.get("inviter")}
    chosen = [node for node in nodes if node["node"] in names or (prefix and node["node"].startswith(prefix))]
    choices = []
    for node in chosen:
        name, silent = node["node"], silent_for(node, now)
        if name == actor:
            reason = "it is the node acting"
        elif name in keep:
            reason = "it is this machine"
        elif name in inviters:
            reason = "it invited other nodes"
        elif not node.get("seen") and name not in names:
            reason = "it never polled: name it to revoke it"
        elif node.get("online"):
            reason = "online"
        elif node.get("inviter") != actor:
            reason = f"invited by {node.get('inviter') or 'the operator'}, not {actor}"
        elif silent < older_than:
            reason = f"silent for {age(silent)} only"
        else:
            reason = ""
        choices.append(Choice(node, reason))
    return choices
