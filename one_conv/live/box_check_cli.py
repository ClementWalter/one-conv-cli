"""`one-conv live box check`: whether a box works from end to end, and what to do when it does not."""

import json
import os
import subprocess
import sys

import click


def add_check_command(box_group: click.Group, launcher: list[str]) -> None:
    from .. import pack
    from . import box_check, box_create

    @box_group.command("check", context_settings={"help_option_names": ["-h", "--help"]}, epilog=(
        "\b\nExamples:\n  one-conv live box check cloud-box\n  one-conv live box check cloud-box --repair\n"
        "  one-conv live box check cloud-box --harness claude --peer other-box --json"))
    @click.argument("node")
    @click.option("--repair", is_flag=True, help="Set the box up again when a row fails, then check once more.")
    @click.option("--peer", default="", help="The other box to exchange a message with. Default: try online managed boxes until one answers.")
    @click.option("--harness", "harnesses", multiple=True, type=click.Choice(sorted(box_create.LOGINS)),
                  help="Check this agent's login and answers. Repeatable. Defaults to configured agents.")
    @click.option("--cwd", default=".", type=click.Path(exists=True, file_okay=False),
                  help="The checkout whose commit the box must hold.")
    @click.option("--reboot", is_flag=True, help="Restart the VM even when an earlier restart was observed.")
    @click.option("--json", "as_json", is_flag=True, help="Emit {node, verdict, repaired, rows} as JSON.")
    def check_command(node, repair, peer, harnesses, cwd, reboot, as_json):
        """Check that NODE works by using it, and name what does not.

        Test sessions on both sides exchange messages, board posts and a transcript, and one real agent per
        harness must answer, which takes a login and a short turn. The box's bridge is killed and must come
        back: agents keep running. The VM is restarted too, but only while no agent, tmux session or terminal login is on it. Both are
        kept as a dated proof: new code repeats the kill, a new service definition both.

        Exit code: 0 ready, 1 failed, 3 when only the exchange with another box is missing because no other
        box answers.
        """
        def read(address: str) -> str:
            result = subprocess.run([*launcher, "local", "thread", address], check=False, capture_output=True, text=True,
                                    timeout=120, stdin=subprocess.DEVNULL)
            return result.stdout if result.returncode == 0 else ""
        try:
            report = box_check.check(node, os.path.abspath(cwd), peer=peer, repairing=repair, fresh_reboot=reboot,
                                     harnesses=harnesses, read=read,
                                     say=lambda line: click.echo(line, err=True))
        except RuntimeError as error:
            raise click.ClickException(pack.redact(str(error))[0]) from None
        if as_json:
            click.echo(json.dumps(report))
        else:
            for line in box_check.lines(report):
                click.echo(line)
        sys.exit(box_check.EXIT[report["verdict"]])
