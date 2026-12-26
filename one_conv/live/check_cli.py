"""`one-conv live run`, `check` and `checks`: heavy commands in turn, and tested diffs to share."""

import json
import os
import shlex
import subprocess
import time

import click

from . import check, check_remote, router, slots, spawn_remote
from .snapshot import SnapshotError

HELP = {"help_option_names": ["-h", "--help"]}
LOG_LINES = 40


def _by() -> str:
    sender = router.whoami()
    return sender.address if sender else "user"


def _span(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds}s" if seconds < 60 else f"{seconds // 60}m{seconds % 60:02}s"


def _short(command: str) -> str:
    """One line of a command that can be a whole script."""
    line = " ".join(command.split())
    return line if len(line) <= 100 else line[:99] + "…"


def _describe(ticket: slots.Ticket) -> str:
    state = "running" if ticket.running else "waiting"
    return f"{state} {_span(time.time() - (ticket.started or ticket.queued))}  {ticket.by}  {_short(ticket.label)}"


def _announce(ahead: list[slots.Ticket], why: str) -> None:
    click.echo(f"queued: {why}. Before you:", err=True)
    for ticket in ahead:
        click.echo(f"  {_describe(ticket)}", err=True)


def _refuse_missing(argv: tuple[str, ...]) -> None:
    if slots.missing(list(argv)):
        raise click.UsageError(f"{argv[0]}: command not found.")


def _verdict(result: check.Result) -> str:
    return "passed" if result.passed else f"FAILED (exit {result.code})"


def _where(result: check.Result) -> str:
    return f" on {result.node}" if result.node else ""


def _show(change: check.Change, result: check.Result, repo: check.Repo) -> None:
    if not result.passed and (output := check.tail(result.log, LOG_LINES)):
        click.echo(output)
    if result.reused:
        click.echo(f"already passed for {result.by} {_span(time.time() - result.finished)} ago on these very files; "
                   "--again tests anew")
    click.echo(f"{_verdict(result)} in {_span(result.seconds)}{_where(result)}: {result.command}")
    click.echo(f"log: {result.log}")
    if result.rewrote:
        click.echo(f"the command rewrote {len(result.rewrote)} tracked file(s), not part of the change: "
                   + ", ".join(result.rewrote[:10]))
    if change.commit == change.base:
        click.echo(f"change {change.id}: that commit, with nothing on top")
    else:
        click.echo(f"change {change.id} on {change.base[:12]}: {check.stat(repo, change)}")
    # Three dots: also what the author committed but never pushed.
    click.echo(f"  read it:   git diff HEAD...{change.id}")
    click.echo(f"  combine:   one-conv live check --with {change.id} --with OTHER --onto BRANCH -- TEST")
    click.echo(f"  land it:   git merge --squash {change.id}, then commit through your hooks")


def add_check_commands(live: click.Group) -> None:
    @live.command("check-job", context_settings=HELP, hidden=True)
    @click.argument("job")
    def check_job(job):
        """Run a check another machine asked for (started by the bridge)."""
        check_remote.run_job(job)

    @live.command("run", context_settings=HELP,
                  epilog="\b\nExamples:\n  one-conv live run -- cargo clippy --release --all-targets\n"
                         "  one-conv live run -- git commit -m 'fix(api): reject empty names'\n"
                         "  one-conv live run --alone -- cargo bench")
    @click.argument("command", nargs=-1, required=True, type=click.UNPROCESSED)
    @click.option("--alone", is_flag=True, help="Wait until no queued command runs, and hold the others back: benchmarks, "
                                                "tests that need most of the memory.")
    def run_command(command, alone):
        """Hand a command to this machine's shared queue, which starts it when there is room.

        You choose: run a command directly when it is light or you need it now, and queue
        what is heavy or can wait. The oldest waiting command starts once the machine has
        25% idle CPU and 20% free memory, 10 seconds after the last start, so that one shows
        its load first. As many run at once as fit, at low priority, and the system shares
        the cores. At least one always runs. Change the limits with ONE_CONV_QUEUE_MIN_CPU,
        ONE_CONV_QUEUE_MIN_MEMORY and ONE_CONV_QUEUE_EVERY.

        Output and exit code are the command's own. Killing this process stops the command.
        The wait counts against your shell tool's timeout, so run it in the background.
        """
        _refuse_missing(command)
        if os.environ.get(slots.INSIDE_ENV):
            # The command around this one already left the queue.
            raise SystemExit(subprocess.run(command, check=False).returncode)
        try:
            with slots.hold(shlex.join(command), os.getcwd(), _by(), alone, _announce) as slot:
                code = slot.run(list(command), os.getcwd(), dict(os.environ))
        except slots.SlotError as error:
            raise click.ClickException(str(error)) from None
        raise SystemExit(code)

    @live.command("check", context_settings=HELP,
                  epilog="\b\nExamples:\n  one-conv live check -- cargo nextest run --release -p api\n"
                         "  one-conv live check --with 3f9a1c2b4d5e --with 77ab01c2d3e4 --onto main -- make check\n"
                         "  one-conv live check -m 'trim the adapter' -- sh -c 'make deps && forge test'")
    @click.argument("command", nargs=-1, required=True, type=click.UNPROCESSED)
    @click.option("--with", "ids", multiple=True, metavar="CHANGE",
                  help="Test this change (id, commit or branch) instead of your working tree; repeat to combine several.")
    @click.option("--onto", metavar="REF", help="What the --with changes are merged onto. Default: HEAD.")
    @click.option("-m", "--message", default="", help="One line that says what the change does.")
    @click.option("--again", is_flag=True, help="Test even when these very files already passed this command.")
    @click.option("--alone", is_flag=True, help="Wait until no queued command runs, and hold the others back.")
    @click.option("--on", "node", metavar="NODE|any",
                  help="Test on this relay machine, or on `any`: here when there is room, else on the machine that can start first.")
    @click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
    def check_command(command, ids, onto, message, again, alone, node, as_json):
        """Test your diff in a shared checkout and get an id teammates can read, combine and land.

        Takes your working tree as it is, uncommitted and new files included, without
        touching it: no commit on your branch, no hook, no stash. The command runs in a
        checkout this machine keeps warm, once the shared queue has room for it (see
        `live run`), so nobody rebuilds in their own worktree. Files git ignores are not
        part of a change: the command must install what it needs.

        --with merges teammates' changes onto a ref without a checkout and tests the result
        once; it names the files when they conflict. A command that passed on the same files
        in the last 24 hours is answered from that result. Exits with the command's code.

        --on tests on another machine of the relay, through its own queue: the change
        travels there with its submodules, needs no git login, and stays readable here
        under its id. That machine must run its bridge with --accept-teleport. A Mac and a
        Linux box can disagree about the same files, so the answer names the machine.
        """
        if onto and not ids:
            raise click.UsageError("--onto needs --with CHANGE.")
        if not node:
            _refuse_missing(command)
        if os.environ.get(slots.INSIDE_ENV):
            raise click.UsageError("this already runs inside `live run` or `live check`; call the test directly.")
        argv = list(command)
        try:
            repo = check.repo_at(os.getcwd())
            check.prune()
            change = check.combine(repo, onto or "HEAD", list(ids), message) if ids else check.from_working_tree(repo, message)
            for row in change.skipped:
                click.echo(f"left out {row['path']}: {row['reason']}", err=True)
            by = _by()
            if node == check_remote.ANY:
                # Without the program here, only another machine can answer.
                node = check_remote.pick(repo, argv)
            if node and node != spawn_remote.own_node():
                result = check_remote.run(node, repo, change, argv, spawn_remote.qualify(by) if ":" in by else by, again, alone,
                                          lambda line: click.echo(line, err=True))
            else:
                _refuse_missing(command)
                result = check.run(repo, change, argv, by, again, alone, _announce)
        except (check.CheckError, slots.SlotError, SnapshotError) as error:
            raise click.ClickException(str(error)) from None
        except subprocess.TimeoutExpired as error:
            raise click.ClickException(f"git did not finish within {error.timeout:.0f} s: {shlex.join(error.cmd[3:6])}") from None
        if as_json:
            click.echo(json.dumps({**vars(result), "change": change.id, "commit": change.commit, "base": change.base,
                                   "passed": result.passed, "skipped": change.skipped}))
        else:
            _show(change, result, repo)
        raise SystemExit(result.code)

    @live.command("checks", context_settings=HELP,
                  epilog="\b\nExamples:\n  one-conv live checks\n  one-conv live checks --all\n"
                         "  one-conv live checks --limit 50 --json")
    @click.option("--limit", default=10, show_default=True, type=click.IntRange(min=1), help="Finished checks to show.")
    @click.option("--all", "everywhere", is_flag=True, help="Also show the queues of the other relay machines.")
    @click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
    def checks_command(limit, everywhere, as_json):
        """Show the heavy commands running and waiting on this machine, and the latest checked changes."""
        try:
            queue = slots.tickets()
            others = check_remote.rooms() if everywhere else []
        except (slots.SlotError, check.CheckError) as error:
            raise click.ClickException(str(error)) from None
        done, need = check.recent(limit=limit), slots.limits()
        idle, memory = slots.load()
        if as_json:
            click.echo(json.dumps({"cpu_idle": idle, "memory_free": memory, "limits": vars(need),
                                   "queue": [{**vars(ticket), "running": ticket.running} for ticket in queue],
                                   "checks": [{**vars(result), "change": result.commit[:12]} for result in done],
                                   **({"machines": [vars(room) for room in others]} if everywhere else {})}))
            return
        busy = sum(ticket.running for ticket in queue)
        lack = slots.shortage(idle, memory, need)
        click.echo(f"{busy} running, {len(queue) - busy} waiting; "
                   + (f"no room for more: {lack}" if lack else f"room for more: CPU {idle:.0f}% idle, memory {memory:.0f}% free"))
        for ticket in queue:
            click.echo(f"  {_describe(ticket)}")
        for room in others:
            click.echo(f"{room.node}: {room.running} running, {room.waiting} waiting; "
                       + (f"no room for more: {room.lack}" if room.lack else "room for more"))
            for row in room.queue:
                state, since = ("running", row["started"]) if row["started"] else ("waiting", row["queued"])
                click.echo(f"  {state} {_span(time.time() - since)}  {row['by']}  {_short(row['label'])}")
        for result in done:
            click.echo(f"{time.strftime('%m-%d %H:%M', time.localtime(result.finished))}  {result.commit[:12]}  "
                       f"{_verdict(result)} in {_span(result.seconds)}{_where(result)}  {result.by}  {_short(result.command)}")
