"""Process-group termination helpers for Runner-owned subprocesses only."""

from __future__ import annotations

import os
import signal
import subprocess
import time


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def terminate_process_group(
    proc: subprocess.Popen[bytes],
    pgid: int,
    *,
    grace_period_seconds: float = 3.0,
    kill_wait_seconds: float = 3.0,
) -> bool:
    """Politely terminate a Runner-owned process group, then SIGKILL survivors.

    Returns True when the process group is confirmed gone. Never touches any
    process outside `pgid`.
    """
    if pgid <= 0:
        return True

    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        try:
            proc.wait(timeout=0.5)
        except (subprocess.TimeoutExpired, OSError):
            pass
        return True
    except PermissionError:
        return False

    deadline = time.monotonic() + max(0.0, grace_period_seconds)
    while time.monotonic() < deadline:
        proc.poll()
        if proc.returncode is not None and not _group_alive(pgid):
            return True
        time.sleep(0.05)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        return False

    kill_deadline = time.monotonic() + max(0.0, kill_wait_seconds)
    while time.monotonic() < kill_deadline:
        proc.poll()
        if proc.returncode is not None and not _group_alive(pgid):
            return True
        time.sleep(0.05)

    try:
        proc.wait(timeout=0.2)
    except (subprocess.TimeoutExpired, OSError):
        pass
    return not _group_alive(pgid)
