"""Process health monitoring — PID-based.

Cross-platform PID-alive check via os.kill(pid, 0) on Unix or
psutil.pid_exists(pid) on Windows. We use psutil for both since it's
already a dep.

This module does NOT do MT5 API health checks (broker connection alive,
symbols loaded, etc.) — that's a strategy-winglet concern. terminal-
manager only cares about the OS process.
"""

from __future__ import annotations

import logging
import subprocess

import psutil

_log = logging.getLogger(__name__)


def is_pid_alive(pid: int) -> bool:
    """Returns True if a process with this PID exists and is running."""
    if pid <= 0:
        return False
    try:
        p = psutil.Process(pid)
        # Zombie / dead processes still have entries; check status
        status = p.status()
        return status not in (psutil.STATUS_DEAD, psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        # Process exists but we can't query — assume alive (fail-safe)
        _log.warning("AccessDenied querying pid=%d, assuming alive", pid)
        return True


def is_proc_alive(proc: subprocess.Popen) -> bool:
    """Check via Popen handle (preferred when available — has actual return code)."""
    return proc.poll() is None


def get_proc_info(pid: int) -> dict | None:
    """Forensic info for a PID (RAM, CPU, status). None if PID doesn't exist."""
    try:
        p = psutil.Process(pid)
        with p.oneshot():
            return {
                "pid": pid,
                "name": p.name(),
                "status": p.status(),
                "rss_mb": round(p.memory_info().rss / (1024 * 1024), 1),
                "create_time": p.create_time(),
            }
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None
