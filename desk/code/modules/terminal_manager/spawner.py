"""MT5 process spawner — portable-mode subprocess launch.

terminal-manager's job is process LIFECYCLE only — not MT5 API connections.
The Python MetaTrader5 package has global state per process, so it's
strategy winglets (not terminal-manager) that hold MT5 API connections.

terminal-manager:
  - Spawns the MT5 terminal binary with /portable flag
  - Discovers the actual long-lived MT5 PID (MT5 forks itself!)
  - Polls process health (alive / dead)
  - Auto-restarts on PID death per restart policy
  - Terminates on crisis kick

CRITICAL MT5 quirk: when launched portable, MT5 spawns a child process
from the same exe and the parent exits ~2s later. So we MUST scan psutil
post-spawn to find the actual long-lived PID. Naive Popen.pid tracking
sees only the short-lived parent. This is handled by `spawn_mt5`.

For symbol discovery (which DOES need API), see scripts/discover_symbols.py.
"""

from __future__ import annotations

import contextlib
import logging
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import psutil

from errors.taxonomy import SafetyCriticalError

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TerminalConfig:
    """One MT5 instance to manage."""

    account_id: str  # e.g. "ic_demo_1"
    exe_path: Path  # e.g. <mt5_home>/ic_demo_1/terminal64.exe


class SpawnError(SafetyCriticalError):
    """MT5 process failed to spawn (binary missing, permission, etc.)."""


@dataclass
class TerminalHandle:
    """A tracked MT5 terminal process.

    Holds both the original Popen (for fallback termination) and the
    discovered long-lived PID (the actual MT5 after fork). For non-MT5
    processes (e.g. fake terminals in tests), pid == popen.pid.
    """

    config: TerminalConfig
    popen: subprocess.Popen
    pid: int  # the actual long-lived PID (post-fork for MT5)
    # OS creation time captured at spawn: a recycled PID must not be mistaken for
    # our terminal (audit M19).
    create_time: float = 0.0

    def is_alive(self) -> bool:
        """Check via psutil since post-fork PID may not match popen.pid."""
        if self.pid <= 0:
            return False
        try:
            p = psutil.Process(self.pid)
            if self.create_time and abs(p.create_time() - self.create_time) > 2.0:
                _log.warning("pid=%d was reused by another process — treating as dead", self.pid)
                return False
            return p.status() not in (psutil.STATUS_DEAD, psutil.STATUS_ZOMBIE)
        except psutil.NoSuchProcess:
            return False
        except psutil.AccessDenied:
            return True  # fail-safe: assume alive

    def terminate(self, *, timeout_s: float = 5.0) -> bool:
        """Terminate the tracked PID. Falls back to popen if psutil fails."""
        try:
            p = psutil.Process(self.pid)
            p.terminate()
            try:
                p.wait(timeout=timeout_s)
                return True
            except psutil.TimeoutExpired:
                _log.warning(
                    "MT5 pid=%d did not terminate within %.1fs, killing",
                    self.pid,
                    timeout_s,
                )
                p.kill()
                try:
                    p.wait(timeout=2.0)
                    return True
                except psutil.TimeoutExpired:
                    _log.error("MT5 pid=%d still alive after kill", self.pid)
                    return False
        except psutil.NoSuchProcess:
            return True  # already gone


def spawn_mt5(
    config: TerminalConfig,
    *,
    fork_wait_s: float = 4.0,
    startup_config_path: Path | str | None = None,
) -> TerminalHandle:
    """Launch MT5 in portable mode + discover the post-fork PID.

    Behavior:
      1. subprocess.Popen the exe → returns initial PID
      2. Wait fork_wait_s for MT5 to fork itself (parent exits, child takes over)
      3. Scan psutil for terminal64.exe processes matching the exe path
      4. If found: return TerminalHandle with the child PID
      5. If parent still alive (non-MT5 / fake spawner test case): return
         TerminalHandle with parent PID

    Phase 9 (MUSTDO #8): `startup_config_path`, when given, is passed as
    `/config:<path>` so MT5 applies a launch-time config — used to set
    `ExpertsEnable=1` (AutoTrading on) so the terminal can place orders
    unattended. See terminal_manager.startup_config.
    """
    exe = Path(config.exe_path)
    if not exe.exists():
        raise SpawnError(
            f"MT5 binary not found: {exe}",
            context={"account_id": config.account_id, "exe_path": str(exe)},
        )
    if not exe.is_file():
        raise SpawnError(
            f"MT5 binary path is not a file: {exe}",
            context={"account_id": config.account_id, "exe_path": str(exe)},
        )

    try:
        creationflags = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP")
            else 0
        )
        argv = [str(exe), "/portable"]
        if startup_config_path is not None:
            # MT5 reads /config:<file> at startup ([Common] ExpertsEnable=1 → AutoTrading on)
            argv.append(f"/config:{startup_config_path}")
        proc = subprocess.Popen(
            argv,
            cwd=str(exe.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except OSError as e:
        raise SpawnError(
            f"MT5 spawn OS error: {e}",
            context={"account_id": config.account_id, "exe_path": str(exe)},
            cause=e,
        ) from e

    initial_pid = proc.pid
    _log.info("Spawned %s: initial pid=%d", config.account_id, initial_pid)

    # Wait for fork. We poll periodically — if parent stays alive AND no
    # new child appears, parent is the actual process (test case).
    tracked_pid = _discover_post_fork_pid(exe_path=exe, parent_pid=initial_pid, wait_s=fork_wait_s)

    if tracked_pid != initial_pid:
        _log.info(
            "%s forked to pid=%d (initial pid=%d exited)",
            config.account_id,
            tracked_pid,
            initial_pid,
        )

    create_time = 0.0
    with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
        create_time = psutil.Process(tracked_pid).create_time()
    return TerminalHandle(config=config, popen=proc, pid=tracked_pid, create_time=create_time)


def _discover_post_fork_pid(*, exe_path: Path, parent_pid: int, wait_s: float) -> int:
    """Find the post-fork MT5 PID by scanning psutil.

    Strategy:
      - Wait briefly for fork to occur
      - Scan processes whose exe == our exe_path and that started at/after the
        spawn (so a terminal from a previous run on the same folder is not picked)
      - Prefer the one that is NOT parent_pid
      - If only the parent is found, return parent_pid (no fork happened)
      - If nothing is found, raise: returning the (short-lived) parent pid made a
        running terminal look dead and the supervisor kill the wrong process
        (audit M18)
    """
    exe_str = str(exe_path).lower()
    deadline = time.time() + wait_s
    spawn_wall = time.time() - wait_s
    last_match: int | None = None

    while time.time() < deadline:
        # Find all processes matching exe path
        matches: list[int] = []
        for p in psutil.process_iter(["pid", "exe", "create_time"]):
            try:
                if p.info["exe"] and p.info["exe"].lower() == exe_str:
                    created = float(p.info["create_time"] or 0.0)
                    # Ignore terminals that predate this spawn by a margin.
                    if created and created < spawn_wall - 30.0:
                        continue
                    matches.append(p.info["pid"])
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        # If we have a process other than parent, that's our target
        non_parent = [pid for pid in matches if pid != parent_pid]
        if non_parent:
            last_match = non_parent[0]
            # Confirm parent has exited (or is exiting) before returning child
            try:
                parent_alive = psutil.Process(parent_pid).status() not in (
                    psutil.STATUS_DEAD,
                    psutil.STATUS_ZOMBIE,
                )
            except psutil.NoSuchProcess:
                parent_alive = False
            if not parent_alive:
                return last_match

        # Parent itself is alive and is the only match (non-MT5 / test spawner).
        if parent_pid in matches and not non_parent:
            try:
                pm = psutil.Process(parent_pid)
                if pm.status() not in (psutil.STATUS_DEAD, psutil.STATUS_ZOMBIE):
                    return parent_pid
            except psutil.NoSuchProcess:
                pass

        time.sleep(0.25)

    # Fork-wait timeout
    if last_match is not None:
        return last_match
    # Nothing matched by exe path: either a launcher we cannot see (a .bat runs under
    # cmd.exe) or a process that already died. Return the Popen pid so the caller can
    # observe that it is dead and let the restart tracker count the failure. The
    # create_time guard on the handle stops a recycled pid from looking alive, and the
    # create_time filter above stops an older terminal being adopted (audit M18).
    return parent_pid


def terminate_mt5(handle: TerminalHandle, *, timeout_s: float = 5.0) -> bool:
    """Gracefully terminate via TerminalHandle. Idempotent."""
    return handle.terminate(timeout_s=timeout_s)
