"""`one-conv live expose PORT`: the command that publishes a local HTTP server on the relay (see expose.py)."""

import json
import logging
import signal
import time

import click

from . import expose

HELP = {"help_option_names": ["-h", "--help"]}


def add_expose_command(live: click.Group) -> None:
    @live.command("expose", context_settings=HELP,
                  epilog="\b\nExamples:\n"
                         "  one-conv live expose 8000\n"
                         "  one-conv live expose 8000 --timeout 300 --json   # first stdout line: {url, expires_at}")
    @click.argument("port", type=click.IntRange(1, 65535))
    @click.option("--timeout", type=click.FloatRange(min=1, max=expose.TTL_MAX), default=expose.TTL_MAX,
                  show_default=True, help="Seconds to stay up; the relay ends any exposure after 15 minutes.")
    @click.option("--json", "as_json", is_flag=True, help="Print the link as one JSON line.")
    def expose_command(port, timeout, as_json):
        """Publish the HTTP server on 127.0.0.1:PORT at a public HTTPS link on the relay.

        Prints https://<relay>/x/<random id>/, then forwards each request on it to
        127.0.0.1:PORT until --timeout, Ctrl-C or SIGTERM, and removes the link on exit.
        Only outbound HTTPS to the relay is used (through HTTPS_PROXY when set), so it
        works where a tunnel cannot, such as a cloud VM behind a proxy. Anyone holding the
        link reaches the server: serve only what a random URL may protect. Bodies cross
        the relay in memory, at most 1 MiB each, and are never stored. Exits 0 when the
        time is up or it is stopped, 1 when the relay refuses or drops the link.
        """
        logging.basicConfig(level=logging.INFO, format="one-conv expose: %(message)s")
        try:
            exposure = expose.Exposure(expose.relay(), port)
            url = exposure.open(timeout)
        except expose.ExposeError as error:
            raise click.ClickException(str(error)) from None

        def stop(signum, frame):
            # Raised, not flagged: the main thread may sit in a 20 s long-poll.
            raise KeyboardInterrupt

        # SIGTERM from a parent process (ecoledirecte link --public), Ctrl-C and a closed terminal all remove the link.
        previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            if as_json:
                click.echo(json.dumps({"url": url, "expires_at": exposure.expires_at, "port": port}))
            else:
                click.echo(url)
            click.echo(f"Forwarding to 127.0.0.1:{port} until {exposure.expires_at}; Ctrl-C to stop.", err=True)
            exposure.serve(time.monotonic() + timeout)
        except KeyboardInterrupt:
            exposure.stop()
        except expose.ExposeError as error:
            raise click.ClickException(str(error)) from None
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            exposure.close()
