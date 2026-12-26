"""Tested diffs that agents share by id, so nobody checks out, rebuilds or re-tests a teammate's branch.

A change is a commit made from a working tree without touching it, kept under `refs/one-conv/changes/`
in the repository's object store, which every worktree of the clone reads. No branch moves and no
hook runs: the change is a proposal, and whoever lands it commits it through the hooks.

A check runs one command on one tree. It waits in the machine-wide queue (`slots`), then takes a
checkout no other check uses, so build output stays warm from one agent's change to the next.
The result is recorded by tree and command, and a tree that already passed is not tested again.
"""

import hashlib
import itertools
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import slots, snapshot
from .model import live_home
from .snapshot import SnapshotError, git

try:
    import fcntl
except ImportError:  # Windows has no flock; the queue refuses to run there first.
    fcntl = None

REFS = "refs/one-conv/changes/"
# A pass older than this may rest on tools or network state that has changed since.
REUSE_SECONDS = 24 * 3600
KEEP_SECONDS = 14 * 24 * 3600
# Checkouts hold build output, often gigabytes.
KEEP_CHECKOUT_SECONDS = 7 * 24 * 3600


class CheckError(Exception):
    """The change could not be made, combined or tested."""


@dataclass
class Change:
    commit: str
    tree: str
    base: str
    skipped: list[dict] = field(default_factory=list)

    @property
    def id(self) -> str:
        return self.commit[:12]


@dataclass
class Result:
    """What one command said about one tree."""

    commit: str
    tree: str
    command: str
    subdir: str
    code: int
    seconds: float
    finished: float
    by: str
    log: str
    # Tracked files the command rewrote in its checkout, such as a formatter or a generator does.
    rewrote: list[str] = field(default_factory=list)
    reused: bool = False
    # The other machine that ran it; empty for this one.
    node: str = ""

    @property
    def passed(self) -> bool:
        return self.code == 0


@dataclass(frozen=True)
class Repo:
    root: str
    key: str
    # The object store every worktree of the clone shares.
    common: str
    # The caller's folder inside the checkout, where its command runs.
    subdir: str


def repo_at(cwd: str) -> Repo:
    try:
        root = git(cwd, "rev-parse", "--show-toplevel").decode().strip()
        common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()
    except SnapshotError:
        raise CheckError(f"{cwd} is not in a git repository.") from None
    subdir = os.path.relpath(os.path.realpath(cwd), os.path.realpath(root))
    return Repo(root, _key(common), common, "" if subdir == "." else subdir)


def repo_in(store: Path, subdir: str) -> Repo:
    """A repository received from another machine, which has objects and no working tree of its own."""
    common = str(store.resolve())
    return Repo(common, _key(common), common, subdir)


def _key(common: str) -> str:
    name = Path(common).parent.name if Path(common).name == ".git" else Path(common).name
    return f"{name}-{hashlib.sha256(common.encode()).hexdigest()[:8]}"


def _line(root: str, *args: str) -> str:
    return git(root, *args).decode().strip()


def _commit_of(root: str, ref: str) -> str:
    try:
        return _line(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    except SnapshotError:
        raise CheckError(f"no commit {ref!r} in this repository.") from None


def _tree_of(root: str, commit: str) -> str:
    return _line(root, "rev-parse", f"{commit}^{{tree}}")


def _keep(repo: Repo, commit: str) -> None:
    """A ref keeps the change from git's garbage collection until `prune` drops it."""
    git(repo.common, "update-ref", REFS + commit[:12], commit)
    with _db() as db:
        db.execute("INSERT OR REPLACE INTO changes VALUES (?, ?, ?)", (commit, repo.common, time.time()))


def _commit(root: str, tree: str, base: str, message: str) -> str:
    # The base's date makes one tree on one base the same id for everybody.
    stamp = _line(root, "show", "-s", "--format=%cI", base)
    return snapshot.commit_tree(root, tree, base, message, {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})


def from_working_tree(repo: Repo, message: str = "") -> Change:
    """The checkout as it is now, uncommitted and untracked files included; HEAD itself when it is clean."""
    head = _commit_of(repo.root, "HEAD")
    carried, skipped = snapshot.plan(repo.root)
    tree = snapshot.write_tree(repo.root, carried) if carried else _tree_of(repo.root, head)
    if tree == _tree_of(repo.root, head):
        commit = head
    else:
        commit = _commit(repo.root, tree, head, message or f"change to {len(carried)} file(s)")
    _keep(repo, commit)
    return Change(commit, tree, head, skipped)


def combine(repo: Repo, onto: str, ids: list[str], message: str = "") -> Change:
    """Everything `ids` have that `onto` lacks, merged on top of `onto` without a checkout."""
    base = tip = _commit_of(repo.root, onto)
    for name in ids:
        commit = _commit_of(repo.root, name)
        # Git's own merge alone: a custom driver can resolve a real conflict in silence.
        merged = subprocess.run(["git", "-C", repo.root, "-c", f"core.attributesFile={os.devnull}", "merge-tree",
                                 "--write-tree", "--name-only", "--no-messages", tip, commit],
                                capture_output=True, text=True, check=False, env=snapshot.environ())
        lines = merged.stdout.splitlines()
        if merged.returncode == 1:
            raise CheckError(f"{name} conflicts with {onto}" + (" and the changes before it" if name != ids[0] else "")
                             + f" in {', '.join(lines[1:])}.")
        if merged.returncode:
            raise CheckError(f"git could not merge {name}: {merged.stderr.strip()}")
        # Both parents, so the next merge knows what this one already brought in.
        tip = snapshot.commit_tree(repo.root, lines[0], tip, f"with {name}", parents=[commit])
    tree = _tree_of(repo.root, tip)
    commit = _commit(repo.root, tree, base, message or f"combine {', '.join(ids)}") if tree != _tree_of(repo.root, base) else base
    _keep(repo, commit)
    return Change(commit, tree, base)


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    folder = live_home()
    folder.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "checks.sqlite3", timeout=30)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE IF NOT EXISTS changes (id TEXT PRIMARY KEY, store TEXT, created REAL)")
        db.execute("CREATE TABLE IF NOT EXISTS checks (repo TEXT, tool TEXT, tree TEXT, command TEXT, subdir TEXT, code INTEGER, "
                   "finished REAL, result TEXT)")
        yield db


def as_result(row: dict) -> Result:
    """Another version, here or on another machine, may have written fields this one does not know."""
    return Result(**{name: row[name] for name in Result.__dataclass_fields__ if name in row})


def _result(row: sqlite3.Row) -> Result:
    return as_result(json.loads(row["result"]))


def _tool(argv: list[str]) -> str:
    """The program the command runs, so another version on another PATH is another check."""
    return os.path.realpath(shutil.which(argv[0]) or argv[0])


def passed_before(repo: Repo, change: Change, argv: list[str]) -> Result | None:
    """The latest pass of this very command on this very tree, while it is fresh."""
    with _db() as db:
        row = db.execute("SELECT result FROM checks WHERE repo = ? AND tool = ? AND tree = ? AND command = ? AND subdir = ? "
                         "AND code = 0 AND finished > ? ORDER BY finished DESC LIMIT 1",
                         (repo.key, _tool(argv), change.tree, shlex.join(argv), repo.subdir,
                          time.time() - REUSE_SECONDS)).fetchone()
    if row is None:
        return None
    found = _result(row)
    found.reused = True
    return found


def recent(repo_key: str | None = None, limit: int = 20) -> list[Result]:
    """Recorded checks, newest first."""
    with _db() as db:
        rows = db.execute("SELECT result FROM checks WHERE ? IS NULL OR repo = ? ORDER BY finished DESC LIMIT ?",
                          (repo_key, repo_key, limit)).fetchall()
    return [_result(row) for row in rows]


def checkouts() -> Path:
    return Path(os.environ.get("ONE_CONV_CHECKOUTS", str(Path.home() / ".cache/one-conv-cli/checkouts")))


@contextmanager
def _claim(repo: Repo) -> Iterator[int]:
    """The number of the first checkout no other check uses, for as long as the block runs; the kernel frees a killed one's."""
    folder = checkouts() / repo.key
    folder.mkdir(parents=True, exist_ok=True)
    for number in itertools.count():
        with (folder / f"tree-{number}.lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            yield number
            return


def prepare(repo: Repo, commit: str, number: int) -> Path:
    """Checkout `number` at `commit`; ignored files, such as build output and dependencies, stay from last time."""
    path = checkouts() / repo.key / f"tree-{number}"
    _prepare(repo.root, path, commit, Path(repo.common))
    os.utime(path)
    return path


def _prepare(root: str, path: Path, commit: str, common: Path, module: str = "") -> None:
    no_hooks = ("-c", f"core.hooksPath={os.devnull}")
    if (path / ".git").exists():
        # Leftovers of the last command would leak into this result.
        git(str(path), "reset", "--hard", "--quiet")
        git(str(path), "clean", "-ffdq")
        git(str(path), *no_hooks, "checkout", "--quiet", "--detach", "--force", commit)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        git(root, "worktree", "prune")
        git(root, *no_hooks, "worktree", "add", "--quiet", "--detach", "--force", str(path), commit)
    if (path / ".gitmodules").exists():
        from . import code, remote

        # A transferred repo has local stores for its private submodules and no origin login.
        if common.parent != (code.live_home() / "code").resolve():
            git(str(path), *no_hooks, "submodule", "update", "--init", "--recursive", "--force", "--quiet")
            return
        try:
            for name, sha in code._links(path, commit).items():
                child = str(Path(module) / name)
                store = code._store(common.name, child)
                if not store.is_dir() or (path / name).resolve() != path.resolve() / name:
                    raise CheckError(f"missing or invalid submodule {child}")
                _prepare(str(store), path / name, sha, common, child)
        except remote.Refused as error:
            raise CheckError(str(error)) from None


def run(repo: Repo, change: Change, argv: list[str], by: str, again: bool = False, alone: bool = False,
        waiting: Callable[[list[slots.Ticket], str], None] = lambda ahead, why: None,
        started: Callable[[], None] = lambda: None) -> Result:
    """The verdict on `change`: a fresh pass of these very files, or a new test once this machine's queue has room."""
    found = None if again else passed_before(repo, change, argv)
    if found:
        return found
    with slots.hold(f"check {change.id}: {shlex.join(argv)}", repo.root, by, alone, waiting) as slot:
        started()
        # A teammate ahead in the queue may have tested these very files.
        return (None if again else passed_before(repo, change, argv)) or test(repo, change, argv, slot, by)


def test(repo: Repo, change: Change, argv: list[str], slot: slots.Slot, by: str) -> Result:
    """Runs `argv` on the change in a warm checkout and records what it said."""
    with _claim(repo) as number:
        return _test(repo, change, argv, slot, by, prepare(repo, change.commit, number))


def _test(repo: Repo, change: Change, argv: list[str], slot: slots.Slot, by: str, path: Path) -> Result:
    folder = path / repo.subdir
    if not folder.is_dir():
        raise CheckError(f"the change has no folder {repo.subdir}.")
    handle, log = tempfile.mkstemp(prefix=f"{change.id}-", suffix=".log", dir=logs())
    began = time.monotonic()
    with os.fdopen(handle, "wb") as output:
        code = slot.run(argv, str(folder), snapshot.environ(), output)
    result = Result(change.commit, change.tree, shlex.join(argv), repo.subdir, code, time.monotonic() - began, time.time(),
                    by, log, git(str(path), "diff", "--name-only").decode().splitlines())
    record(repo, argv, result)
    return result


def logs() -> Path:
    folder = live_home() / "checks"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def record(repo: Repo, argv: list[str], result: Result) -> None:
    # What passed on another machine says nothing about this one, so it never answers a check here.
    tool = f"{result.node}:{argv[0]}" if result.node else _tool(argv)
    with _db() as db:
        db.execute("INSERT INTO checks VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (repo.key, tool, result.tree, result.command, result.subdir, result.code, result.finished,
                    json.dumps(vars(result))))


def prune(now: float | None = None) -> None:
    """Forgets old changes, results and logs, and deletes checkouts nobody used lately."""
    now = now or time.time()
    with _db() as db:
        for row in db.execute("SELECT id, store FROM changes WHERE created < ?", (now - KEEP_SECONDS,)).fetchall():
            if Path(row["store"]).is_dir():
                try:
                    git(row["store"], "update-ref", "-d", REFS + row["id"][:12])
                except SnapshotError:
                    pass
            db.execute("DELETE FROM changes WHERE id = ?", (row["id"],))
        for row in db.execute("SELECT result FROM checks WHERE finished < ?", (now - KEEP_SECONDS,)).fetchall():
            Path(_result(row).log).unlink(missing_ok=True)
        db.execute("DELETE FROM checks WHERE finished < ?", (now - KEEP_SECONDS,))
    for path in checkouts().glob("*/*"):
        if path.is_dir() and path.stat().st_mtime < now - KEEP_CHECKOUT_SECONDS:
            shutil.rmtree(path, ignore_errors=True)


def stat(repo: Repo, change: Change) -> str:
    """`3 files changed, 20 insertions(+), 4 deletions(-)`."""
    return _line(repo.root, "diff", "--shortstat", change.base, change.commit)


def tail(path: str, lines: int) -> str:
    try:
        return "\n".join(Path(path).read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return ""
