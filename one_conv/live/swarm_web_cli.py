"""`one-conv live swarm-view`: the command that serves the swarm web page (see swarm_web.py)."""

import errno
import webbrowser
from collections.abc import Callable

import click

from . import swarm_web

HELP = {"help_option_names": ["-h", "--help"]}
# The same address on every run, so an open tab or a bookmark keeps working.
DEFAULT_PORT = 8791


def bind(snapshots: swarm_web.Snapshots, port: int | None):
    """A server on `port`, or on the default one, or on any free port when another viewer holds the default."""
    try:
        return swarm_web.make_server(snapshots, DEFAULT_PORT if port is None else port)
    except OSError as error:
        if error.errno != errno.EADDRINUSE:
            raise
        if port is not None:
            raise click.ClickException(f"Port {port} is taken. Pass another --port, or none to pick a free one.") from None
        return swarm_web.make_server(snapshots, 0)


def add_swarm_view_command(live: click.Group, turns: Callable[[str], list | None]) -> None:
    """Adds the command; `turns(address)` reads a cursor or agy session (see one_conv_cli)."""

    @live.command("swarm-view", context_settings=HELP,
                  epilog="\b\nExamples:\n  one-conv live swarm-view\n  one-conv live swarm-view 3f9a1c\n"
                         "  one-conv live swarm-view --no-open --port 9000")
    @click.argument("swarm_id", required=False)
    @click.option("--port", type=click.IntRange(0, 65535),
                  help=f"Port on 127.0.0.1; 0 picks a free one. Default: {DEFAULT_PORT}, or a free one when taken.")
    @click.option("--no-open", is_flag=True, help="Only print the address; do not open a browser.")
    def swarm_view_command(swarm_id, port, no_open):
        """Open a web page that shows each swarm: its org chart, board, direct messages and timeline.

        Lists every swarm on the relay, stopped ones included, whichever machines its members
        run on, and follows them while they work. Members on other machines are read from
        the relay's archive, up to a minute or two late. Its buttons pause, resume and
        stop a swarm on every machine. It answers on 127.0.0.1 alone and lives until Ctrl-C.
        """
        snapshots = swarm_web.Snapshots(swarm_web.Source(turns))
        server = bind(snapshots, port)
        snapshots.start()
        url = f"http://127.0.0.1:{server.server_address[1]}/" + (f"#{swarm_id}" if swarm_id else "")
        click.echo(url)
        click.echo("Ctrl-C to stop.", err=True)
        if not no_open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
