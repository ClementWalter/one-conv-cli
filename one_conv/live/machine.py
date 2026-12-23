"""How much of this machine is free right now, as its kernel reports it, on macOS and Linux."""

import ctypes
import sys
import time
from functools import cache
from pathlib import Path

# Long enough to smooth out a compiler that pauses between two files.
WINDOW_SECONDS = 3.0
_TICK_WRAP = 2 ** 32
_HOST_CPU_LOAD_INFO = 3
_IDLE_STATE = 2


@cache
def _host() -> tuple[ctypes.CDLL, int]:
    # Once: every call hands out one more reference to the same port.
    library = ctypes.CDLL(None)
    return library, library.mach_host_self()


def cpu_ticks() -> tuple[int, ...] | None:
    """Clock ticks since boot, over all cores: idle first, then every other state; None where unknown."""
    if sys.platform == "darwin":
        library, host = _host()
        states, count = (ctypes.c_uint32 * 4)(), ctypes.c_uint32(4)
        if library.host_statistics(host, _HOST_CPU_LOAD_INFO, states, ctypes.byref(count)):
            return None
        return (states[_IDLE_STATE], *(ticks for state, ticks in enumerate(states) if state != _IDLE_STATE))
    try:
        user, nice, system, idle, *rest = map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9])
    except (OSError, ValueError, IndexError):
        return None
    # Waiting for a disk leaves the core free.
    return (idle + rest[0], user, nice, system, *rest[1:])


def idle_percent(before: tuple[int, ...], after: tuple[int, ...]) -> float:
    """The share of all cores that did nothing between two readings."""
    spent = [(new - old) % _TICK_WRAP for old, new in zip(before, after, strict=True)]
    return 100 * spent[0] / (sum(spent) or 1)


def memory_free_percent() -> float | None:
    """The share of memory a new command can take without pushing others to swap; None where unknown."""
    if sys.platform == "darwin":
        level, size = ctypes.c_int(), ctypes.c_size_t(ctypes.sizeof(ctypes.c_int))
        failed = _host()[0].sysctlbyname(b"kern.memorystatus_level", ctypes.byref(level), ctypes.byref(size), None, 0)
        return None if failed else float(level.value)
    try:
        rows = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
        return 100 * int(rows["MemAvailable"].split()[0]) / int(rows["MemTotal"].split()[0])
    except (OSError, ValueError, KeyError):
        return None


class Meter:
    """Idle CPU over the last few seconds; call `idle` regularly."""

    def __init__(self) -> None:
        self._readings: list[tuple[float, tuple[int, ...]]] = []

    def idle(self) -> float | None:
        """Percent of all cores idle, or None until a whole window was watched."""
        now, ticks = time.monotonic(), cpu_ticks()
        if ticks is None:
            return None
        self._readings.append((now, ticks))
        while len(self._readings) > 2 and now - self._readings[1][0] >= WINDOW_SECONDS:
            self._readings.pop(0)
        since, before = self._readings[0]
        return idle_percent(before, ticks) if now - since >= WINDOW_SECONDS else None
