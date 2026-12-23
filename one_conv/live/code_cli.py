"""Exchange Git commits between a caller and a box without checking them out."""

import json
import os

import click

from . import code, remote


def add_code_commands(live: click.Group) -> None:
    @live.group("code")
    def group():
        """Send or fetch commits in the current repository over the Worker relay."""

    def exchange(operation, node, ref, cwd, as_json):
        try:
            result = operation(node, cwd or os.getcwd(), ref)
        except (remote.Refused, remote.Unreachable, OSError) as error:
            raise click.ClickException(str(error)) from None
        click.echo(json.dumps(result) if as_json else f"{result['ref']} {result['commit']}")

    @group.command("send", epilog="Example: one-conv live code send worker topic")
    @click.argument("node")
    @click.argument("ref", default="HEAD")
    @click.option("--cwd", type=click.Path(exists=True, file_okay=False), help="Repository folder. Defaults to this folder.")
    @click.option("--json", "as_json", is_flag=True, help="Emit {ref, commit} as JSON.")
    def send(node, ref, cwd, as_json):
        """Send REF (default HEAD) to NODE as a remote-tracking ref or tested change id."""
        exchange(code.send, node, ref, cwd, as_json)

    @group.command("fetch", epilog="Example: one-conv live code fetch worker 3f9a1c2b4d5e")
    @click.argument("node")
    @click.argument("ref", default="HEAD")
    @click.option("--cwd", type=click.Path(exists=True, file_okay=False), help="Repository folder. Defaults to this folder.")
    @click.option("--json", "as_json", is_flag=True, help="Emit {ref, commit} as JSON.")
    def fetch(node, ref, cwd, as_json):
        """Fetch REF (default HEAD), a branch, commit or tested change id, without moving HEAD."""
        exchange(code.fetch, node, ref, cwd, as_json)
