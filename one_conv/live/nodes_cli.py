"""`one-conv live nodes`: list the relay's nodes with their last poll, and prune offline ones this node invited."""

import json
import time
from contextlib import contextmanager
from pathlib import Path

import click

from . import bridge, hubclient, invite, nodes, tunnel

HELP = {"help_option_names": ["-h", "--help"]}


def _settings(path: str | None) -> dict:
    """{hub, node, token, hub_port} of this machine's bridge, or of the settings file at PATH."""
    if path is None:
        saved = bridge.settings()
    else:
        try:
            saved = json.loads(Path(path).expanduser().read_text())
        except (OSError, ValueError) as error:
            raise click.ClickException(f"--as-settings {path}: {error}") from None
        # A hub.json names the relay `url`; serve.json and bootstrap files name it `hub`.
        saved = {**saved, "hub": saved.get("hub") or saved.get("url")} if isinstance(saved, dict) else {}
    if not (saved.get("hub") and saved.get("token")):
        raise click.ClickException("No relay connection: run `one-conv live join` with an invite, or pass "
                                   "--as-settings with a {hub, node, token} file.")
    return saved


@contextmanager
def _client(path: str | None):
    """A relay client acting with the token of PATH's settings, or this machine's."""
    saved = _settings(path)
    try:
        with invite.reach(saved["hub"], saved.get("hub_port") or invite.DEFAULT_HUB_PORT) as url:
            yield hubclient.HubClient(url, saved["token"], saved.get("node"))
    except (tunnel.TunnelError, ValueError) as error:
        raise click.ClickException(str(error)) from None


def _relay_error(error: Exception) -> click.ClickException:
    if isinstance(error, hubclient.HubRefused) and error.status == 404:
        return click.ClickException("this relay has no /v1/nodes yet: deploy relay-worker (npx wrangler deploy)")
    return click.ClickException(str(error))


def add_node_commands(live: click.Group) -> None:
    @live.group("nodes", context_settings=HELP, invoke_without_command=True,
                epilog="\b\nExamples:\n"
                       "  one-conv live nodes\n"
                       "  one-conv live nodes ls --json\n"
                       "  one-conv live nodes prune --prefix cloud- --older-than 1d --as-settings boot.json\n"
                       "  one-conv live nodes prune cloud-618b03df --as-settings boot.json --yes")
    @click.pass_context
    def nodes_group(ctx):
        """The machines holding a relay token: list them (the default), prune offline ones."""
        if ctx.invoked_subcommand is None:
            ctx.invoke(list_command)

    @nodes_group.command("ls", context_settings=HELP,
                         epilog="\b\nExamples:\n  one-conv live nodes ls\n  one-conv live nodes ls --json")
    @click.option("--as-settings", "as_settings", metavar="PATH",
                  help="Act with the token in this {hub, node, token} file instead of this machine's.")
    @click.option("--json", "as_json", is_flag=True, help="Emit the relay's node list as JSON.")
    def list_command(as_settings=None, as_json=False):
        """List every machine holding a relay token: online or not, last poll, sessions, inviter.

        A node is online while its bridge polled within the relay's 60 s lease.
        """
        with _client(as_settings) as client:
            try:
                rows = nodes.listed(client)
            except (hubclient.HubRefused, hubclient.HubUnavailable) as error:
                raise _relay_error(error) from None
        if as_json:
            click.echo(json.dumps(rows))
            return
        now = time.time()
        width = max(len("NODE"), *(len(row["node"]) for row in rows))
        click.echo(f"{'NODE':<{width}}  {'STATUS':<7}  {'LAST SEEN':<10}  {'SESSIONS':>8}  INVITER")
        for row in rows:
            click.echo(f"{row['node']:<{width}}  {'online' if row.get('online') else 'offline':<7}  "
                       f"{nodes.last_seen(row, now):<10}  {row.get('sessions', 0):>8}  {row.get('inviter') or '-'}")

    @nodes_group.command("prune", context_settings=HELP,
                         epilog="\b\nExamples:\n"
                                "  one-conv live nodes prune --prefix cloud- --older-than 1d --as-settings boot.json\n"
                                "  one-conv live nodes prune --prefix cloud- --as-settings boot.json --yes\n"
                                "  one-conv live nodes prune studio-old --yes     # a node this machine invited")
    @click.argument("names", nargs=-1, metavar="[NODE]...")
    @click.option("--prefix", help="Every node whose name starts with this, such as cloud-.")
    @click.option("--older-than", "older_than", default=nodes.DEFAULT_OLDER_THAN, show_default=True,
                  help="Only nodes silent this long: 90s, 15m, 2h, 1d.")
    @click.option("--as-settings", "as_settings", metavar="PATH",
                  help="Act with the token in this {hub, node, token} file: the node that invited them.")
    @click.option("--yes", is_flag=True, help="Revoke. Without it, only lists what would be revoked.")
    def prune_command(names, prefix, older_than, as_settings, yes):
        """Revoke the relay tokens of offline nodes the acting node invited.

        Pick nodes by NODE name or --prefix. Online nodes, nodes another node invited, nodes
        that invited others (a bootstrap node), the acting node and this machine are always
        kept. The relay deletes a revoked node's token and its published sessions.
        """
        if not names and not prefix:
            raise click.UsageError("name the nodes to prune, or pass --prefix")
        try:
            seconds = invite.parse_ttl(older_than)
        except invite.InviteError as error:
            raise click.UsageError(f"--older-than: {error}") from None
        with _client(as_settings) as client:
            try:
                actor = client.request("GET", "/v1/whoami")["node"]
                rows = nodes.listed(client)
            except (hubclient.HubRefused, hubclient.HubUnavailable) as error:
                raise _relay_error(error) from None
            unknown = sorted(set(names) - {row["node"] for row in rows})
            if unknown:
                raise click.ClickException(f"no such node: {', '.join(unknown)} (see `one-conv live nodes`)")
            here = bridge.settings().get("node")
            now = time.time()
            choices = nodes.plan(rows, actor, list(names), prefix, seconds, now, {here} if here else set())
            if not choices:
                click.echo(f"No node starts with {prefix!r}.", err=True)
                return
            width = max(len("NODE"), *(len(choice.node["node"]) for choice in choices))
            click.echo(f"{'NODE':<{width}}  {'LAST SEEN':<10}  ACTION")
            for choice in choices:
                action = "revoke" if choice.revoke else f"keep: {choice.reason}"
                click.echo(f"{choice.node['node']:<{width}}  {nodes.last_seen(choice.node, now):<10}  {action}")
            doomed = [choice.node["node"] for choice in choices if choice.revoke]
            if not yes:
                click.echo(f"Dry run as {actor}: rerun with --yes to revoke {len(doomed)} node(s).", err=True)
                return
            failed = []
            for node in doomed:
                try:
                    nodes.revoke(client, node)
                    click.echo(f"revoked {node}", err=True)
                except (hubclient.HubRefused, hubclient.HubUnavailable) as error:
                    failed.append(node)
                    click.echo(f"{node}: {error}", err=True)
            if failed:
                raise click.ClickException(f"not revoked: {', '.join(failed)}")
