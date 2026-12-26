"""Send reachable Git objects without an origin login or a change to an agent's working tree."""

import hashlib
import random
import re
import subprocess
import tempfile
import threading
import time
from contextlib import closing, suppress
from pathlib import Path

from . import box_create, remote, snapshot, transfer
from .model import live_home

SHA = re.compile(r"[a-f0-9]{40}")
# How long a sender waits while a machine receives as many commits as it can.
TURN_SECONDS = 300.0
CHANGE = "refs/one-conv/changes/"
# The receiving node alone owns its upload, and only the sender that opened it can finish it.
_receivers: dict[tuple[str, str], transfer.Receiver] = {}
_lock = threading.Lock()
_repositories: dict[str, threading.Lock] = {}


def git(folder: Path, *args, data=None) -> str:
    try:
        return snapshot.git(str(folder), *args, data=data).decode().strip()
    except snapshot.SnapshotError as error:
        raise remote.Refused(str(error)) from None


def _root(cwd: str) -> Path:
    return Path(git(Path(cwd), "rev-parse", "--show-toplevel"))


def _store(name: str, module: str = "") -> Path:
    remote.checkout_path("0" * 40, name)
    root = live_home() / "code"
    if module:
        root = live_home() / "code-modules" / hashlib.sha256(module.encode()).hexdigest()
    return root / name


def _links(folder: Path, commit: str) -> dict:
    entries = git(folder, "ls-tree", "-rz", commit).split("\0")
    return {entry.partition("\t")[2]: entry.split()[2] for entry in entries if entry.startswith("160000 ")}


def _manifest(root: Path, commit: str, module: str = "") -> dict:
    """Follow gitlinks at the requested commit, even if a submodule's working tree is ahead."""
    result = {module: commit}
    for path, target in _links(root / module, commit).items():
        sub = root / module / path
        if not (sub / ".git").exists() or sub.resolve() != sub:
            raise remote.Refused(f"initialize submodule {path} here before sending this commit")
        result.update(_manifest(root, target, str(Path(module) / path)))
    return result


def _refs(repo: Path) -> list:
    if not repo.exists():
        return []
    return git(repo, "for-each-ref", "--sort=-committerdate", "--count=64", "--format=%(objectname)").splitlines()


def _has(name: str, commit: str, modules: list) -> dict:
    path = Path.home() / remote.checkout_path(commit, name)
    present = path.is_dir() and git(path, "rev-parse", "HEAD") == commit
    return {"dir": str(path) if present else "", "refs": _refs(_store(name)),
            "modules": {module: _refs(_store(name, module)) for module in modules if module}}


def _stream(repo: Path, args: list, **kwargs):
    result = subprocess.run(["git", "-C", str(repo), *args], env=snapshot.environ(), stderr=subprocess.PIPE,
                            timeout=900, check=False, **kwargs)
    if result.returncode:
        raise remote.Refused(f"git {args[0]} failed: {result.stderr.decode(errors='replace')[-400:]}")


def _pack(file, root: Path, commit: str, refs: list) -> int:
    known = [ref for ref in refs if SHA.fullmatch(ref)]
    if commit in known:
        return 0
    # Git refuses an exclusion absent from the source clone.
    types = git(root, "cat-file", "--batch-check=%(objecttype)", data="".join(f"{r}\n" for r in known).encode())
    exclude = [f"^{ref}" for ref, kind in zip(known, types.splitlines()) if kind == "commit"]
    start = file.tell()
    _stream(root, ["pack-objects", "--stdout", "--revs", "--threads=1"],
            input="\n".join([commit, *exclude, ""]).encode(), stdout=file)
    return file.tell() - start


def _unpack(file, repo: Path, commit: str, size: int):
    if not SHA.fullmatch(commit) or not isinstance(size, int) or size < 0:
        raise remote.Refused("invalid Git pack description")
    if size:
        # index-pack reads to EOF, so each submodule needs a bounded input.
        with tempfile.TemporaryFile() as part:
            while size:
                data = file.read(min(size, transfer.CHUNK))
                if not data:
                    raise remote.Refused("incomplete Git pack")
                part.write(data)
                size -= len(data)
            part.seek(0)
            _stream(repo, ["index-pack", "--stdin", "--strict"], stdin=part, stdout=subprocess.DEVNULL)
    git(repo, "cat-file", "-e", f"{commit}^{{commit}}")


def _checkout(name: str, commit: str, module: str, modules: set, target: Path):
    repo = _store(name, module)
    if target.exists() and (target / ".git").exists():
        if git(target, "rev-parse", "HEAD") != commit:
            raise remote.Refused(f"{target} has moved since the last checkout; refusing to overwrite it")
    else:
        git(repo, "worktree", "add", "--detach", str(target), commit)
    links = _links(repo, commit)
    if links:
        git(target, "submodule", "init")
    for path, sha in links.items():
        child = str(Path(module) / path)
        if child not in modules or (target / path).resolve() != target / path:
            raise remote.Refused(f"missing or invalid submodule {child}")
        _checkout(name, sha, child, modules, target / path)


def _update(repo: Path, node: str, branch: str, commit: str, change: bool) -> dict:
    ref = CHANGE + commit[:12] if change else f"refs/remotes/{node}/{branch}"
    git(repo, "check-ref-format", ref)
    git(repo, "update-ref", "--no-deref", ref, commit)
    return {"ref": ref, "commit": commit}


def _receive(file, request: dict, source: str) -> dict:
    name = request["name"]
    parts = request["parts"]
    commit = parts[""][0]
    target = Path.home() / remote.checkout_path(commit, name)
    for module, (sha, size) in parts.items():
        repo = _store(name, module)
        repo.mkdir(parents=True, exist_ok=True)
        if not (repo / "HEAD").exists():
            git(repo, "init", "--bare")
        _unpack(file, repo, sha, size)
        if module or request.get("checkout"):
            git(repo, "update-ref", f"refs/one-conv/received/{sha}", sha)
    if not request.get("checkout"):
        return _update(_store(name), source, request["branch"], commit, request["change"])
    _checkout(name, commit, "", set(parts), target)
    return {"dir": str(target)}


def _resolve(root: Path, ref: str) -> tuple[str, str, bool]:
    change = bool(re.fullmatch(r"[a-f0-9]{12}", ref) and
                  git(root, "for-each-ref", "--format=%(refname)", CHANGE + ref) == CHANGE + ref)
    selected = CHANGE + ref if change else ref
    sha = git(root, "rev-parse", "--verify", "--end-of-options", selected + "^{commit}")
    branch = git(root, "rev-parse", "--verify", "--symbolic-full-name", "--end-of-options", selected)
    return sha, branch.removeprefix("refs/heads/") if branch.startswith("refs/heads/") else sha[:12], change


def _put(node: str, sleep=time.sleep) -> str:
    """Opens an upload. A machine receives a few at a time, so a crowd of senders takes turns."""
    deadline = time.monotonic() + TURN_SECONDS
    while True:
        try:
            return remote.call(node, "code-put")["id"]
        except remote.Refused as error:
            if "at most" not in str(error) or time.monotonic() > deadline:
                raise
        sleep(random.uniform(1, 4))


def name_of(cwd: str) -> str:
    """What other machines call the repository at `cwd`."""
    return Path(box_create.remote_folder(cwd)).name


def send(node: str, cwd: str, ref: str = "HEAD", *, checkout=False, modules=False, name="") -> dict:
    """Give `node` a commit: in a working tree with `checkout`, with its submodules' commits with `modules`."""
    root = _root(cwd)
    name = name or name_of(cwd)
    commit, branch, change = _resolve(root, ref)
    commits = _manifest(root, commit) if checkout or modules else {"": commit}
    known = remote.call(node, "code-has", name=name, commit=commit, modules=list(commits))
    with tempfile.TemporaryFile() as file:
        parts = {}
        for module, sha in commits.items():
            refs = known["modules"].get(module, []) if module else known["refs"]
            parts[module] = [sha, _pack(file, root / module, sha, refs)]
        ident = _put(node)
        try:
            transfer.upload(ident, file)
            return remote.call(node, "code-finish", timeout=1200, id=ident, name=name, checkout=checkout,
                               parts=parts, sha256=transfer.digest(file), branch=branch, change=change)
        except BaseException:
            with suppress(remote.Refused, remote.Unreachable):
                remote.call(node, "code-cancel", id=ident)
            raise


def _fetch(request: dict) -> dict:
    name, ref = request["name"], request["ref"]
    repo = _store(name)
    if ref == "HEAD":
        folders = [Path(row[9:]) for row in git(repo, "worktree", "list", "--porcelain").splitlines()
                   if row.startswith("worktree ") and row[9:] != str(repo)]
        if len(folders) != 1:
            raise remote.Refused("name the branch, commit or change id to fetch from this repository")
        repo = folders[0]
    commit, branch, change = _resolve(repo, ref)
    with tempfile.TemporaryFile() as file:
        size = _pack(file, repo, commit, request["refs"])
        transfer.upload(request["id"], file)
        return {"sha256": transfer.digest(file), "size": size, "commit": commit, "branch": branch, "change": change}


def fetch(node: str, cwd: str, ref: str = "HEAD") -> dict:
    root = _root(cwd)
    name = name_of(cwd)
    with closing(transfer.Receiver()) as receiver:
        ident = receiver.begin(lambda _: receiver.close())
        result = remote.call(node, "code-fetch", timeout=1100, id=ident, name=name, ref=ref, refs=_refs(root))
        _unpack(receiver.verified(result["sha256"]), root, result["commit"], result["size"])
        return _update(root, node, result["branch"], result["commit"], result["change"])


def _take(sender: str, ident: str):
    with _lock:
        return _receivers.pop((sender, ident), None)


def handle(request: dict, sender: str) -> dict:
    kind = request["kind"]
    if kind == "code-has":
        return _has(request["name"], request["commit"], request.get("modules", []))
    if kind == "code-fetch":
        return _fetch(request)
    if kind == "code-put":
        receiver = transfer.Receiver()

        def expire(ident):
            if previous := _take(sender, ident):
                previous.close()

        ident = receiver.begin(expire)
        with _lock:
            _receivers[sender, ident] = receiver
        return {"id": ident}
    receiver = _take(sender, request["id"])
    if receiver is None:
        raise remote.Refused("unknown or expired code transfer")
    with closing(receiver):
        if kind == "code-cancel":
            return {}
        file = receiver.verified(request["sha256"])
        # Concurrent hires can initialize the same bare repository or worktree.
        with _lock:
            repository = _repositories.setdefault(request["name"], threading.Lock())
        with repository:
            return _receive(file, request, sender.partition("/")[0])
