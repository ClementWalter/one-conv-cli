"""Keep named variables out of the files Codex writes. Runs on a box: `python - NAME...`, this file on stdin.

Codex saves the environment of its shell, values included, in ~/.codex/shell_snapshots. Variables listed in
`shell_environment_policy.exclude` stay out of it, and out of the commands Codex runs. Standard library
only: it runs before anything else is known to work there.
"""

import json
import os
import re
import sys
import tempfile
import tomllib
from pathlib import Path

TABLE = "shell_environment_policy"
HEADER = re.compile(rf"^\s*\[\s*{TABLE}\s*\]\s*(#.*)?$")
ANY_HEADER = re.compile(r"^\s*\[")
EXCLUDE = re.compile(r"^\s*exclude\s*=")


def parsed(text: str) -> dict | None:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None


def excluding(text: str, names: list[str]) -> str:
    """The config with `names` excluded and every other setting as it was; ValueError when it cannot.

    Only comments on or inside the replaced list are lost.
    """
    before = parsed(text)
    if before is None:
        raise ValueError("it is not valid TOML")
    policy = before.get(TABLE, {})
    if not isinstance(policy, dict):
        raise ValueError(f"{TABLE} is not a table")
    known = policy.get("exclude", [])
    if not isinstance(known, list) or not all(isinstance(entry, str) for entry in known):
        raise ValueError(f"exclude in {TABLE} is not a list of names")
    wanted = [*known, *(name for name in names if name not in known)]
    if wanted == known:
        return text
    expected = {**before, TABLE: {**policy, "exclude": wanted}}
    entry = f"exclude = {json.dumps(wanted, ensure_ascii=False)}"
    lines = text.splitlines()
    start = next((at for at, line in enumerate(lines) if HEADER.match(line)), None)
    if start is None:
        candidates = ["\n".join([*lines, "", f"[{TABLE}]", entry]) + "\n"]
    else:
        end = next((at for at in range(start + 1, len(lines)) if ANY_HEADER.match(lines[at])), len(lines))
        old = next((at for at in range(start + 1, end) if EXCLUDE.match(lines[at])), None)
        # The old list may span lines: the right cut is the one that leaves every other setting unchanged.
        cuts = [(start + 1, start + 1)] if old is None else [(old, stop) for stop in range(old + 1, len(lines) + 1)]
        candidates = ["\n".join([*lines[:first], entry, *lines[stop:]]) + "\n" for first, stop in cuts]
    found = next((candidate for candidate in candidates if parsed(candidate) == expected), None)
    if found is None:
        raise ValueError(f"its {TABLE} is written in a way this cannot edit: write it as a [{TABLE}] table")
    return found


def protect(home: Path, names: list[str]) -> None:
    """Exclude `names` in the config under `home`, then delete the snapshots that already hold one of them."""
    config = (home / ".codex" / "config.toml").resolve()
    text = config.read_text(encoding="utf-8") if config.exists() else ""
    changed = excluding(text, names)
    if changed != text:
        config.parent.mkdir(mode=0o700, exist_ok=True)
        # Private from its first byte, and never over a file of the user's.
        handle, fresh = tempfile.mkstemp(prefix="config.toml.", dir=config.parent)
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(changed)
        os.replace(fresh, config)
    for snapshot in (home / ".codex" / "shell_snapshots").glob("*"):
        if snapshot.is_file() and any(name in snapshot.read_text(errors="replace") for name in names):
            snapshot.unlink()


if __name__ == "__main__":
    try:
        protect(Path.home(), sys.argv[1:])
    except (OSError, ValueError) as error:
        raise SystemExit(f"~/.codex/config.toml: {error}") from None
