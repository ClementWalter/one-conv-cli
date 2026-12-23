"""`one-conv live box`: the cloud VMs this machine rents, powers on and off, and deletes."""

import json
import os

import click

from . import box
from .cli import HELP, examples


def add_box_commands(live: click.Group) -> None:
    @live.group("box", context_settings=HELP,
                epilog=examples("one-conv live box add cloud-box --scaleway 0123abcd-... --zone fr-par-1 --yes",
                                "one-conv live box ls",
                                "one-conv live box ssh cloud-box -- wa login",
                                "one-conv live box start cloud-box --yes",
                                "one-conv live box stop cloud-box --yes",
                                "one-conv live box rm box-test --delete-vm --yes"))
    def box_group():
        """Cloud VMs on the relay that this machine powers on for a teleport and off when idle.

        Join the VM as a node first (`live invite` here, `live join --accept-teleport` there), then
        register it with `live box add`. `live teleport` to a box that is off powers it on; this
        machine's bridge powers it off after 30 min with no busy session on it and nobody logged in
        to it over ssh (ONE_CONV_BOX_IDLE_MINUTES; 0 never). Its disk stays, so what is installed there stays.
        Uses the provider's CLI logged in here (Scaleway: scw).
        """

    @box_group.command("add", context_settings=HELP)
    @click.argument("node")
    @click.option("--scaleway", "server", required=True, help="The Scaleway instance id of NODE's VM.")
    @click.option("--zone", default="fr-par-1", show_default=True, help="The instance's zone.")
    @click.option("--user", default="", help="The box account the bridge checks for ssh logins (default: this machine's user name).")
    @click.option("--yes", is_flag=True, help="Register. Without it, only says what would be registered.")
    def box_add(node, server, zone, user, yes):
        """Register NODE's VM so teleports power it on and the bridge powers it off when idle."""
        if not yes:
            click.echo(f"DRY-RUN: would register box {node} (scaleway {server} in {zone}). Re-run with --yes.")
            return
        boxes = box.load()
        boxes[node] = box.Box(node=node, provider="scaleway", server=server, zone=zone, user=user)
        try:
            current = box.state(boxes[node])
        except box.BoxError as error:
            raise click.ClickException(str(error)) from None
        box.save(boxes)
        click.echo(f"registered box {node} (scaleway {server} in {zone}, {current}) in {box.registry_path()}")

    @box_group.command("ls", context_settings=HELP)
    @click.option("--json", "as_json", is_flag=True, help="Emit [{node, provider, server, zone, state}] as JSON.")
    def box_ls(as_json):
        """List registered boxes and whether their VM runs."""
        rows = []
        for item in box.load().values():
            try:
                current = box.state(item)
            except box.BoxError as error:
                current = f"unknown ({error})"
            rows.append({**box.asdict(item), "state": current})
        if as_json:
            click.echo(json.dumps(rows))
            return
        if not rows:
            click.echo("No boxes. Register one with `one-conv live box add NODE --scaleway ID`.")
        for row in rows:
            click.echo(f"{row['node']:<16} {row['state']:<10} {row['provider']} {row['server']} {row['zone']}")

    @box_group.command("start", context_settings=HELP)
    @click.argument("node")
    @click.option("--yes", is_flag=True, help="Power on. Without it, only says what would happen.")
    def box_start(node, yes):
        """Power NODE's VM on and wait until it runs; its bridge reconnects a minute later."""
        item = box.load().get(node)
        if item is None:
            raise click.ClickException(f"{node} is not a registered box (`one-conv live box ls`)")
        if not yes:
            click.echo(f"DRY-RUN: would power on {node} (compute is billed while it runs). Re-run with --yes.")
            return
        try:
            click.echo(f"powered on {node}" if box.start(item) else f"{node} already runs")
        except box.BoxError as error:
            raise click.ClickException(str(error)) from None

    @box_group.command("ssh", context_settings=HELP,
                       epilog=examples("one-conv live box ssh cloud-box", "one-conv live box ssh cloud-box -- wa login"))
    @click.argument("node")
    @click.argument("command", nargs=-1, type=click.UNPROCESSED)
    def box_ssh(node, command):
        """Open a terminal on NODE's VM, powering it on first when it is off.

        Runs `ssh -t` as the box's user, with COMMAND (after `--`) when given. The bridge keeps
        the box on while someone is logged in to it.
        """
        item = box.load().get(node)
        if item is None:
            raise click.ClickException(f"{node} is not a registered box (`one-conv live box ls`)")
        try:
            if box.state(item) != box.RUNNING:
                click.echo(f"powering on {node}...", err=True)
                box.start(item)
            host = box.address(item)
        except box.BoxError as error:
            raise click.ClickException(str(error)) from None
        if not host:
            raise click.ClickException(f"{node} has no public IP")
        if not box.wait_ssh(host):
            raise click.ClickException(f"{node} ({host}) did not accept ssh within {box.SSH_WAIT_SECONDS:g}s")
        argv = box.ssh_command(item, host, command)
        os.execvp(argv[0], argv)

    @box_group.command("stop", context_settings=HELP)
    @click.argument("node")
    @click.option("--yes", is_flag=True, help="Power off. Without it, only says what would happen.")
    def box_stop(node, yes):
        """Power NODE's VM off now; its disk stays. Sessions running there end."""
        item = box.load().get(node)
        if item is None:
            raise click.ClickException(f"{node} is not a registered box (`one-conv live box ls`)")
        if not yes:
            click.echo(f"DRY-RUN: would power off {node}; sessions running there end. Re-run with --yes.")
            return
        try:
            click.echo(f"powered off {node}" if box.stop(item) else f"{node} was not running")
        except box.BoxError as error:
            raise click.ClickException(str(error)) from None

    @box_group.command("rm", context_settings=HELP,
                       epilog=examples("one-conv live box rm box-test --yes",
                                       "one-conv live box rm box-test --delete-vm --yes"))
    @click.argument("node")
    @click.option("--delete-vm", is_flag=True,
                  help="Also delete the VM with its IPs and disks, which stop all its billing. Cannot be undone.")
    @click.option("--yes", is_flag=True, help="Remove. Without it, only says what would happen.")
    def box_rm(node, delete_vm, yes):
        """Unregister NODE so teleports and the bridge leave its VM alone; with --delete-vm, delete the VM too.

        Without --delete-vm the VM keeps running or stays off as it is, and an off VM still bills its
        disk and IPs.
        """
        boxes = box.load()
        item = boxes.get(node)
        if item is None:
            raise click.ClickException(f"{node} is not a registered box (`one-conv live box ls`)")
        what = f"delete {node}'s VM {item.server} with its IPs and disks, and unregister it" if delete_vm \
            else f"unregister {node}; its VM {item.server} is left as it is"
        if not yes:
            click.echo(f"DRY-RUN: would {what}. Re-run with --yes.")
            return
        if delete_vm:
            try:
                box.delete(item)
            except box.BoxError as error:
                raise click.ClickException(str(error)) from None
        del boxes[node]
        box.save(boxes)
        click.echo(f"deleted {node}'s VM and unregistered it" if delete_vm else f"unregistered {node}; its VM is left as it is")
