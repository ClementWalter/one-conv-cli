"""`one-conv live box`: the cloud VMs this machine rents, powers on and off, and deletes.

A box another machine rented for this one is driven through that machine: `start`, `stop` and `rm`
look for it once the name is not registered here.
"""

import json
import os

import click

from . import box, box_create
from .cli import HELP, examples


def _registered(node: str) -> box.Box:
    item = box.load().get(node)
    if item is None:
        raise click.ClickException(f"{node} is not a registered box (`one-conv live box ls`)")
    return item


def _through_broker(node: str, kind: str, timeout: float, **fields) -> bool:
    """Do `kind` through the machine that rented `node` for this one; False when no machine did."""
    broker = box_create._remote(node)
    if not broker:
        return False
    box_create._ask(broker, kind, timeout=timeout, name=node, **fields)
    return True


def _defaults(env: tuple[str, ...], op_account: str | None, template: str | None, unset: tuple[str, ...] = ()) -> box.Defaults:
    """The stored defaults without `unset`, with this call's options on top."""
    known, given = box.load_defaults(), box.parse_env(env)
    inherited = {name: reference for name, reference in known.env.items() if name not in {*given, *unset}}
    if inherited and op_account is not None and op_account != known.op_account:
        raise box.BoxError(f"{', '.join(inherited)} from `box defaults` is in the 1Password account {known.op_account}: "
                           f"give it again with --env, or use --op-account {known.op_account}")
    found = box.Defaults({**inherited, **given}, known.op_account if op_account is None else op_account,
                         template or known.template)
    box.check_account(found.env, found.op_account)
    return found


def _login_lines(node: str, missing: dict[str, str]) -> list[str]:
    return [f"{node}: {harness} is not set up. To run it there: one-conv live box ssh {node} -- {login}"
            for harness, login in missing.items()]


ENV_OPTION = click.option("--env", "env", multiple=True, metavar="NAME=op://VAULT/ITEM/FIELD",
                          help="A variable the box's agents get, as a 1Password reference. Repeatable.")
ACCOUNT_OPTION = click.option("--op-account", default=None, help="The 1Password account that holds the references; required with any.")
TEMPLATE_OPTION = click.option("--template", default=None, help="The Coder template to rent from.")


def add_box_commands(live: click.Group, launcher: list[str]) -> None:
    @live.group("box", context_settings=HELP,
                epilog=examples("one-conv live box create review-1 review-2 --yes",
                                "one-conv live box add cloud-box --scaleway 0123abcd-... --zone fr-par-1 --yes",
                                "one-conv live box ls",
                                "one-conv live box ssh cloud-box -- wa login",
                                "one-conv live box start cloud-box --yes",
                                "one-conv live box stop cloud-box --yes",
                                "one-conv live box rm review-1 --delete-vm --yes"))
    def box_group():
        """Cloud VMs on the relay that this machine powers on for an agent and off when idle.

        `create` rents a Coder workspace and makes it a node agents can run on. A VM made
        elsewhere joins as a node first (`live invite` here, `live join --accept-teleport` there),
        then `add` registers it. `live teleport` to a box that is off powers it on; this
        machine's bridge powers it off after 30 min with no busy session on it and nobody logged in
        to it over ssh (ONE_CONV_BOX_IDLE_MINUTES; 0 never). Its disk stays, so what is installed there stays.
        Uses the provider's CLI logged in here (scw or coder).
        """

    from .box_check_cli import add_check_command
    add_check_command(box_group, launcher)

    @box_group.command("create", context_settings=HELP,
                       epilog=examples("one-conv live box create review-1 --yes",
                                       "one-conv live box create build-1 build-2 build-3 --yes",
                                       "one-conv live box create review-1 --env CODEX_ACCESS_TOKEN=op://Work/codex/token --yes"))
    @click.argument("nodes", nargs=-1, required=True, metavar="NODE...")
    @ENV_OPTION
    @ACCOUNT_OPTION
    @TEMPLATE_OPTION
    @click.option("--cwd", default=".", type=click.Path(exists=True, file_okay=False, resolve_path=True),
                  help="The repository whose commit the boxes get (default: this folder).")
    @click.option("--no-check", is_flag=True, help="Stop once installed: send no code and prove nothing.")
    @click.option("--json", "as_json", is_flag=True, help="Emit {node: {missing_logins, check, report} or {error}} as JSON.")
    @click.option("--yes", is_flag=True, help="Rent them. Without it, only says what would happen.")
    def box_create_command(nodes, env, op_account, template, cwd, no_check, as_json, yes):
        """Rent one Coder VM per NODE, install what agents need, join each to the relay, and check it.

        A box is called ready only after `live box check` saw it work: messages answered in every
        direction, the board, its transcripts, the bridge back after a kill and a reboot.

        They are created at the same time. A box whose setup stopped halfway is finished by the
        same command. Without a Coder login here, a machine that accepts to (`live serve
        --accept-boxes`) rents them with its own settings.
        """
        nodes = list(dict.fromkeys(nodes))
        try:
            for node in nodes:
                box_create.check_name(node)
            defaults = _defaults(env, op_account, template)
            broker = box_create.renter()
        except box.BoxError as error:
            raise click.ClickException(str(error)) from None
        if not yes:
            where = f"through {broker}" if broker else f"from template {defaults.template}"
            click.echo(f"DRY-RUN: would rent {', '.join(nodes)} {where}. Re-run with --yes.")
            return
        if broker and (env or op_account or template):
            raise click.ClickException(f"{broker} rents the box with its own settings: --env, --op-account and --template "
                                       "do nothing here")
        say = lambda line: click.echo(line, err=True)
        done = box_create.create_all(nodes, defaults, say=say, broker=broker, given=box.parse_env(env))
        rows = {node: {"error": str(found)} if isinstance(found, box.BoxError) else {"missing_logins": found}
                for node, found in done.items()}
        ours = box_create.owned_here(broker)
        usable = [node for node, row in rows.items() if "error" not in row]
        if usable and not no_check:
            for node, (code, report) in box_create.finish(usable, cwd, say).items():
                rows[node] |= {"check": code, "report": report}
        if as_json:
            click.echo(json.dumps(rows))
        for node, row in rows.items():
            if "error" in row:
                click.echo(f"{node}: failed: {row['error']}", err=True)
                # Never for a VM that is someone else's: the name alone does not make it ours.
                if node in ours:
                    click.echo(f"  finish it with the same command, or delete it: one-conv live box rm {node} --delete-vm --yes",
                               err=True)
            elif not as_json:
                click.echo("\n".join([f"{node}: installed and on the relay", *_login_lines(node, row["missing_logins"]),
                                      *filter(None, [row.get("report")])]))
        codes = {box_create.FAILED if "error" in row else row.get("check", box_create.READY) for row in rows.values()}
        # Any other code, a killed check included, is a failure, and a failed box outranks an unproven one.
        if codes - {box_create.READY, box_create.UNPROVEN}:
            raise SystemExit(box_create.FAILED)
        raise SystemExit(max(codes))

    @box_group.command("defaults", context_settings=HELP,
                       epilog=examples("one-conv live box defaults",
                                       "one-conv live box defaults --env CODEX_ACCESS_TOKEN=op://Work/codex/token "
                                       "--op-account work.1password.com --yes"))
    @ENV_OPTION
    @ACCOUNT_OPTION
    @TEMPLATE_OPTION
    @click.option("--unset", multiple=True, metavar="NAME", help="Forget a variable. Repeatable.")
    @click.option("--yes", is_flag=True, help="Store them. Without it, only shows the result.")
    def box_defaults(env, op_account, template, unset, yes):
        """Show or set what every box created from this machine starts with.

        A box that exists keeps its own, and gets those it lacks the next time `box create` runs on it.
        """
        try:
            defaults = _defaults(env, op_account, template, unset)
        except box.BoxError as error:
            raise click.ClickException(str(error)) from None
        changed = defaults != box.load_defaults()
        if changed and yes:
            box.save_defaults(defaults)
        click.echo(json.dumps(box.asdict(defaults), indent=2))
        if changed and not yes:
            click.echo("DRY-RUN: nothing stored. Re-run with --yes.", err=True)

    @box_group.command("add", context_settings=HELP)
    @click.argument("node")
    @click.option("--scaleway", default="", help="The Scaleway instance id of NODE's VM.")
    @click.option("--coder", default="", metavar="OWNER/NAME", help="The Coder workspace that is NODE.")
    @click.option("--zone", default="fr-par-1", show_default=True, help="The Scaleway instance's zone.")
    @click.option("--user", default="", help="The box account to ssh in as (default: this machine's user name; `coder` on Coder).")
    @click.option("--yes", is_flag=True, help="Register. Without it, only says what would be registered.")
    def box_add(node, scaleway, coder, zone, user, yes):
        """Register NODE's VM so teleports power it on and the bridge powers it off when idle."""
        if bool(scaleway) == bool(coder):
            raise click.UsageError("Give one of --scaleway ID or --coder OWNER/NAME.")
        provider, server, zone = ("scaleway", scaleway, zone) if scaleway else ("coder", coder, "")
        where = f"{provider} {server}" + (f" in {zone}" if zone else "")
        if not yes:
            click.echo(f"DRY-RUN: would register box {node} ({where}). Re-run with --yes.")
            return
        item = box.Box(node=node, provider=provider, server=server, zone=zone, user=user)
        try:
            current = box.state(item)
        except box.BoxError as error:
            raise click.ClickException(str(error)) from None
        with box.editing() as boxes:
            boxes[node] = item
        click.echo(f"registered box {node} ({where}, {current}) in {box.registry_path()}")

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
            click.echo("No boxes. Rent one with `one-conv live box create NODE --yes`, or register one with "
                       "`one-conv live box add NODE --scaleway ID`.")
        for row in rows:
            click.echo(f"{row['node']:<16} {row['state']:<10} {row['provider']} {row['server']} {row['zone']}")

    @box_group.command("start", context_settings=HELP)
    @click.argument("node")
    @click.option("--yes", is_flag=True, help="Power on. Without it, only says what would happen.")
    def box_start(node, yes):
        """Power NODE's VM on, wait until it runs, and give its agents their variables again.

        Run it as well to renew a token changed in 1Password; agents already running keep the old one.
        """
        item = box.load().get(node)
        if not yes and item is not None:
            click.echo(f"DRY-RUN: would power on {node} (compute is billed while it runs). Re-run with --yes.")
            return
        try:
            if item is None:
                if not yes or not _through_broker(node, "box-start", 300, refresh=True):
                    _registered(node)
                click.echo(f"powered on {node}")
                return
            started = box.start(item)
            if item.env:
                box.wake(item)
                box.push_env(item)
        except box.BoxError as error:
            raise click.ClickException(str(error)) from None
        click.echo(f"powered on {node}" if started else f"{node} already runs")

    @box_group.command("ssh", context_settings=HELP,
                       epilog=examples("one-conv live box ssh cloud-box", "one-conv live box ssh cloud-box -- wa login"))
    @click.argument("node")
    @click.argument("command", nargs=-1, type=click.UNPROCESSED)
    def box_ssh(node, command):
        """Open a terminal on NODE's VM, powering it on first when it is off.

        Runs `ssh -t` as the box's user, with COMMAND (after `--`) when given. The bridge keeps
        the box on while someone is logged in to it.
        """
        item = _registered(node)
        try:
            if box.state(item) != box.RUNNING:
                click.echo(f"powering on {node}...", err=True)
                box.start(item)
            host = box.address(item)
            if item.provider == "coder":
                box.wake(item)
        except box.BoxError as error:
            raise click.ClickException(str(error)) from None
        if not host:
            raise click.ClickException(f"{node} has no public IP")
        if item.provider != "coder" and not box.wait_ssh(host):
            raise click.ClickException(f"{node} ({host}) did not accept ssh within {box.SSH_WAIT_SECONDS:g}s")
        argv = box.ssh_command(item, host, command)
        os.execvp(argv[0], argv)

    @box_group.command("stop", context_settings=HELP)
    @click.argument("node")
    @click.option("--yes", is_flag=True, help="Power off. Without it, only says what would happen.")
    def box_stop(node, yes):
        """Power NODE's VM off now; its disk stays. Sessions running there end."""
        item = box.load().get(node)
        if not yes and item is not None:
            click.echo(f"DRY-RUN: would power off {node}; sessions running there end. Re-run with --yes.")
            return
        try:
            if item is None:
                if not yes or not _through_broker(node, "box-stop", 300):
                    _registered(node)
                click.echo(f"powered off {node}")
                return
            click.echo(f"powered off {node}" if box.stop(item) else f"{node} was not running")
        except box.BoxError as error:
            raise click.ClickException(str(error)) from None

    @box_group.command("rm", context_settings=HELP,
                       epilog=examples("one-conv live box rm box-test --yes",
                                       "one-conv live box rm box-test --delete-vm --yes"))
    @click.argument("node")
    @click.option("--delete-vm", is_flag=True,
                  help="Also delete the VM with its IPs and disks, which stop all its billing, and its relay token. Cannot be undone.")
    @click.option("--yes", is_flag=True, help="Remove. Without it, only says what would happen.")
    def box_rm(node, delete_vm, yes):
        """Unregister NODE so teleports and the bridge leave its VM alone; with --delete-vm, delete the VM too.

        Without --delete-vm the VM keeps running or stays off as it is, and an off VM still bills its
        disk and IPs.
        """
        item = box.load().get(node)
        if item is None and not delete_vm:
            _registered(node)
        what = f"delete {node}'s VM with its IPs and disks, and forget it" if delete_vm \
            else f"unregister {node}; its VM {item.server} is left as it is"
        if not yes:
            if item is None:
                _registered(node)
            click.echo(f"DRY-RUN: would {what}. Re-run with --yes.")
            return
        try:
            if item is None:
                if not _through_broker(node, "box-delete", 300):
                    _registered(node)
            elif delete_vm:
                box_create.remove(item)
            else:
                with box.editing() as boxes:
                    boxes.pop(node, None)
        except box.BoxError as error:
            raise click.ClickException(str(error)) from None
        click.echo(f"deleted {node}'s VM and unregistered it" if delete_vm else f"unregistered {node}; its VM is left as it is")
