"""Freed memory goes back to the system.

glibc gives threads their own memory pools (up to 8 per CPU core) and keeps
what is freed in them for the next allocation there. Tentacle starts short
threads all day (syncs, webhooks, list and guide work), each building large
lists for a moment, so in weeks every pool had once been full: a live install
held 3 GB after 20 days, of which 2.2 GB was freed memory in 98 pools.
"""
import ctypes
import logging
import time

logger = logging.getLogger(__name__)

EVERY_MINUTES = 10
_LOG_FROM_MB = 100


def _held_mb() -> int:
    """This process's memory, in RAM and swapped out."""
    kb = 0
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith(("VmRSS:", "VmSwap:")):
                kb += int(line.split()[1])
    return kb // 1024


def give_back() -> int:
    """Return freed memory to the system; the MB it got back. Does nothing
    where there is no malloc_trim (not glibc)."""
    try:
        trim = ctypes.CDLL(None).malloc_trim
        before = _held_mb()
    except (AttributeError, OSError, TypeError, ValueError):
        return 0
    started = time.monotonic()
    trim(ctypes.c_size_t(0))
    back = max(0, before - _held_mb())
    if back >= _LOG_FROM_MB:
        logger.info(f"[Memory] {back} MB of freed memory given back to the system "
                    f"in {time.monotonic() - started:.1f}s, {before - back} MB in use")
    return back
