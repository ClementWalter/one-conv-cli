"""Lets agy's terminal sandbox start on a Linux that forbids it.

agy runs commands without a question only inside its sandbox. Ubuntu 23.10 and later let a program create the
user namespace a sandbox needs only when an AppArmor profile names it. Without one, agy says so in its log
and asks a person before every command, whatever its mode. The profile names agy alone and grants nothing else.
"""

import subprocess
from pathlib import Path
from shutil import which

SWITCH = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
PROFILE = Path("/etc/apparmor.d/one-conv-agy")


def restricted() -> bool:
    """Whether this system refuses user namespaces to programs without a profile."""
    try:
        return SWITCH.read_text().strip() == "1"
    except OSError:
        return False


def profile(binary: str) -> str:
    return f"""# Lets agy start its terminal sandbox. Written by `one-conv live install`.
abi <abi/4.0>,
include <tunables/global>

profile one-conv-agy "{binary}" flags=(unconfined) {{
  userns,
}}
"""


def _wanted() -> str:
    found = which("agy")
    return profile(str(Path(found).resolve())) if found else ""


def allowed() -> bool:
    try:
        return PROFILE.read_text() == _wanted()
    except OSError:
        return False


def allow() -> None:
    """Write and load the profile, as root through sudo; RuntimeError with the reason when that needs a person."""
    for command, text in ((["tee", str(PROFILE)], _wanted()), (["apparmor_parser", "-r", str(PROFILE)], "")):
        done = subprocess.run(["sudo", "-n", *command], input=text, capture_output=True, text=True, check=False, timeout=60)
        if done.returncode:
            raise RuntimeError(f"agy's sandbox stays off, so agy asks before every command here: `sudo {' '.join(command)}` "
                               f"failed: {done.stderr.strip()[-300:]}. Run `one-conv live install --harness agy --yes` as a "
                               "user who may use sudo without a password")
