"""Supervisor primitives: spawn detached, prove it is ours, stop it cleanly.

The three problems this solves, in order:

1. **A terminal has to stay open.** `spawn_detached` starts the brain with no
   console window and its output going to a log file, so closing a shell cannot
   take the platform with it.
2. **"The port answers" is not proof.** Readiness is a successful `system.status`
   reply, which carries the brain's own pid, boot time and winglet states.
3. **Stopping means killing.** `stop_brain` asks the brain to shut itself down
   (`system.shutdown` → normal reverse-order winglet stop), waits, and only then
   falls back to terminating the pid.

Everything here is import-safe on Windows and testable: the bus probe is a
parameter, so a test can drive the state machine without a real brain.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .state import (
    ProcessRecord,
    RuntimeRecord,
    clear_record,
    pid_alive,
    read_record,
    runtime_file,
    write_record,
)

PROCESS_TERMINATE = 0x0001


class SupervisorError(RuntimeError):
    """The supervisor cannot do what was asked (and says why)."""


@dataclass
class StartResult:
    record: RuntimeRecord
    ready: bool
    waited_s: float
    answer: dict[str, Any] | None = None
    detail: str = ""


@dataclass
class StopResult:
    stopped: bool
    path: str  # "graceful" | "terminated" | "not_running"
    detail: str = ""


@dataclass
class StatusResult:
    running: bool
    record: RuntimeRecord | None
    answer: dict[str, Any] | None = None
    pid_alive: bool = False
    port_open: bool = False
    # Answered `system.status` with boot_complete=true: every winglet subscribed.
    ready: bool = False
    detail: str = ""
    problems: list[str] = field(default_factory=list)


# ---------- bus probe ----------


async def _call_async(topic: str, payload: dict[str, Any], bus_url: str, timeout_s: float) -> Any:
    from bus.client import BusClient

    client = BusClient(name="desk-ctl", url=bus_url)
    await client.connect()
    try:
        return await client.call(topic, payload, timeout_s=timeout_s)
    finally:
        await client.close()


def bus_call(topic: str, payload: dict[str, Any], bus_url: str, timeout_s: float = 3.0) -> Any:
    """Run one command against the bus; None when the bus cannot be reached."""
    try:
        return asyncio.run(_call_async(topic, payload, bus_url, timeout_s))
    except (OSError, TimeoutError, ConnectionError):
        return None
    except Exception:  # noqa: BLE001 — an unreachable bus must not crash the CLI
        return None


def bus_status(bus_url: str, timeout_s: float = 3.0) -> dict[str, Any] | None:
    """`system.status` result, or None when the brain does not answer."""
    result = bus_call("system.status", {}, bus_url, timeout_s)
    if result is None or not getattr(result, "ok", False):
        return None
    payload = result.result
    return payload if isinstance(payload, dict) else None


def wait_for_bus(
    bus_url: str,
    *,
    timeout_s: float = 60.0,
    interval_s: float = 0.4,
    probe: Callable[[], dict[str, Any] | None] | None = None,
    ready_only: bool = False,
) -> tuple[dict[str, Any] | None, float]:
    """Poll until the brain answers `system.status`. Returns (answer, waited).

    `ready_only=True` keeps polling while the brain answers but has not finished
    booting (`boot_complete` false) — an answer proves the bus is up, not that the
    modules a caller is about to use have subscribed. A brain that does not report
    the field at all is treated as ready, so older builds still start.
    """
    check = probe or (lambda: bus_status(bus_url))
    started = time.monotonic()
    while True:
        answer = check()
        if answer is not None and (not ready_only or is_boot_complete(answer)):
            return answer, time.monotonic() - started
        if time.monotonic() - started >= timeout_s:
            return None, time.monotonic() - started
        time.sleep(interval_s)


def is_boot_complete(answer: dict[str, Any] | None) -> bool:
    """Whether a `system.status` answer says the brain finished starting.

    Missing field = older brain: assume complete rather than hang forever.
    """
    if not isinstance(answer, dict):
        return False
    return bool(answer.get("boot_complete", True))


def port_open(host: str, port: int, timeout_s: float = 0.5) -> bool:
    import socket

    with contextlib.suppress(OSError), socket.create_connection((host, port), timeout=timeout_s):
        return True
    return False


# ---------- spawn ----------


def spawn_detached(
    argv: list[str],
    *,
    cwd: Path | str,
    env: dict[str, str] | None = None,
    log_path: Path | str | None = None,
    creationflags: int | None = None,
) -> subprocess.Popen[bytes]:
    """Start a process that outlives this one and owns no console window."""
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env if env is not None else os.environ.copy(),
        "stdin": subprocess.DEVNULL,
    }
    log_handle = None
    if log_path is not None:
        path = Path(log_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        log_handle = open(path, "ab", buffering=0)  # noqa: SIM115 — owned by the child
        kwargs["stdout"] = log_handle
        kwargs["stderr"] = subprocess.STDOUT
    else:
        kwargs["stdout"] = subprocess.DEVNULL
        kwargs["stderr"] = subprocess.DEVNULL
    if sys.platform == "win32":
        # CREATE_NO_WINDOW: no window; NEW_PROCESS_GROUP: a Ctrl-C in the parent
        # terminal cannot reach the brain.
        kwargs["creationflags"] = creationflags or (
            subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        kwargs["start_new_session"] = True
    try:
        return subprocess.Popen(argv, **kwargs)
    finally:
        if log_handle is not None:
            log_handle.close()


def _terminate(pid: int) -> bool:
    """Hard-stop a pid we did not spawn (no Popen handle available)."""
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if not handle:
            return False
        try:
            return bool(kernel32.TerminateProcess(handle, 1))
        finally:
            kernel32.CloseHandle(handle)
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
        return True
    return False


def terminate_pid(pid: int) -> bool:
    """Public wrapper: hard-stop a process the supervisor did not spawn."""
    return _terminate(pid)


# ---------- start ----------


def start_brain(
    *,
    state_dir: Path | str,
    code_root: Path | str,
    python_exe: str | None = None,
    entry: Path | str | None = None,
    bus_host: str = "127.0.0.1",
    bus_port: int = 7777,
    extra_env: dict[str, str] | None = None,
    ready_timeout_s: float = 90.0,
    log_path: Path | str | None = None,
    probe: Callable[[], dict[str, Any] | None] | None = None,
    version: str = "",
    extra_argv: list[str] | None = None,
    db_root: Path | str | None = None,
) -> StartResult:
    """Start the brain detached and wait until it answers `system.status`."""
    state_dir = Path(state_dir)
    code_root = Path(code_root)
    record = read_record(state_dir)
    if record is not None and record.brain is not None and pid_alive(record.brain.pid):
        raise SupervisorError(
            f"a brain is already running (pid {record.brain.pid}); run `stop` first"
        )

    bus_url = f"ws://{bus_host}:{bus_port}"
    # A brain started outside this supervisor (run_ui.ps1, a manual python -m) leaves
    # no record. Spawning a second one would fail to bind while wait_for_bus adopts the
    # FOREIGN brain's answer and reports success (audit H9).
    existing = bus_call("system.status", {}, bus_url, timeout_s=1.5)
    if existing is not None and getattr(existing, "ok", False):
        payload = getattr(existing, "result", None) or {}
        raise SupervisorError(
            f"a brain is already answering on {bus_url} "
            f"(pid {payload.get('pid', '?')}); run `stop` first"
        )

    entry = Path(entry) if entry is not None else code_root / "scripts" / "desk_run.py"
    if not entry.is_file():
        raise SupervisorError(f"brain entry point not found: {entry}")

    env = os.environ.copy()
    env["DESK_STATE_DIR"] = str(state_dir)
    env["DESK_BUS_HOST"] = bus_host
    env["DESK_BUS_PORT"] = str(bus_port)
    # Only override the DB root when asked: the brains have their own defaults
    # (desk/code/desk-data, desk/state/operator_dbs) and silently moving an existing
    # install's databases would look like data loss. `DESK_STATE_DIR` is a different
    # variable — runtime.json/logs follow it, the DBs do not.
    if db_root is not None:
        env["DESK_DB_ROOT"] = str(db_root)
    env.update(extra_env or {})

    bus_url = f"ws://{bus_host}:{bus_port}"
    log_path = Path(log_path) if log_path is not None else state_dir / "logs" / "brain.log"
    argv = [python_exe or sys.executable, str(entry), *(extra_argv or [])]

    proc = spawn_detached(argv, cwd=code_root, env=env, log_path=log_path)
    answer, waited = wait_for_bus(bus_url, timeout_s=ready_timeout_s, probe=probe, ready_only=True)
    if answer is None:
        if pid_alive(proc.pid):
            _terminate(proc.pid)
        raise SupervisorError(
            f"brain (pid {proc.pid}) did not become ready within "
            f"{ready_timeout_s:.0f}s (`system.status` with boot_complete=true) — "
            f"see {log_path}"
        )

    # The pid we spawned is not necessarily the brain: a venv's python.exe is a
    # launcher that re-executes the real interpreter as a child, so killing the
    # pid we know would leave the brain running. `system.status` reports the
    # process that actually answers — that is the pid to record and to stop.
    reported = answer.get("pid") if isinstance(answer, dict) else None
    pid = reported if isinstance(reported, int) and reported > 0 else proc.pid
    # The brain reports the DB root it actually opened; that beats anything the
    # supervisor assumed, so tooling (reboot preflight, diagnostics) trusts it.
    reported_root = answer.get("db_root") if isinstance(answer, dict) else None
    effective_db_root = reported_root or (str(db_root) if db_root is not None else "")

    new_record = RuntimeRecord(
        brain=ProcessRecord(
            pid=pid,
            started_at=datetime.now(tz=UTC).isoformat(),
            argv=argv,
            log_path=str(log_path),
            bus_url=bus_url,
            port=bus_port,
            extra={
                "state_dir": str(state_dir),
                "db_root": effective_db_root,
                "launcher_pid": proc.pid,
            },
        ),
        ui=record.ui if record is not None else None,
        version=version,
        state_dir=str(state_dir),
    )
    write_record(state_dir, new_record)
    return StartResult(
        record=new_record,
        ready=True,
        waited_s=waited,
        answer=answer,
        detail=f"brain pid {pid} answering on {bus_url}",
    )


# ---------- stop ----------


def stop_brain(
    *,
    state_dir: Path | str,
    bus_url: str | None = None,
    graceful_timeout_s: float = 20.0,
    kill_timeout_s: float = 10.0,
) -> StopResult:
    """Ask the brain to stop; terminate only if it does not."""
    state_dir = Path(state_dir)
    record = read_record(state_dir)
    if record is None or record.brain is None:
        return StopResult(stopped=True, path="not_running", detail="no runtime record")
    brain = record.brain
    if not pid_alive(brain.pid):
        clear_record(state_dir, process="brain")
        return StopResult(
            stopped=True, path="not_running", detail=f"pid {brain.pid} was already gone"
        )
    if not _pid_identity_ok(brain.pid, brain.started_at):
        # Windows recycles PIDs: terminating a number from a stale record can kill
        # an unrelated process (audit H9).
        clear_record(state_dir, process="brain")
        return StopResult(
            stopped=True,
            path="stale",
            detail=(
                f"recorded pid {brain.pid} is not the process we started "
                "(pid reused) — record cleared, nothing was killed"
            ),
        )

    url = bus_url or brain.bus_url or "ws://127.0.0.1:7777"
    called = bus_call("system.shutdown", {}, url, timeout_s=5.0)
    if (
        called is not None
        and getattr(called, "ok", False)
        and _wait_pid_gone(brain.pid, graceful_timeout_s)
    ):
        clear_record(state_dir, process="brain")
        return StopResult(stopped=True, path="graceful", detail="system.shutdown accepted")

    if _terminate(brain.pid) and _wait_pid_gone(brain.pid, kill_timeout_s):
        clear_record(state_dir, process="brain")
        return StopResult(
            stopped=True,
            path="terminated",
            detail=(
                "brain did not stop on request"
                if called is None or not getattr(called, "ok", False)
                else "brain did not finish shutting down in time"
            ),
        )
    return StopResult(stopped=False, path="failed", detail=f"pid {brain.pid} is still alive")


def _wait_pid_gone(pid: int, timeout_s: float, interval_s: float = 0.2) -> bool:
    started = time.monotonic()
    while time.monotonic() - started < timeout_s:
        if not pid_alive(pid):
            return True
        time.sleep(interval_s)
    return not pid_alive(pid)


def _pid_identity_ok(pid: int, started_at: str | None, tolerance_s: float = 10.0) -> bool:
    """True when `pid` still looks like the process we recorded.

    Compares the OS process creation time with the recorded start time. Returns
    True when the check is impossible (no timestamp, psutil missing) so a broken
    guard never turns `stop` into a no-op.
    """
    if not started_at:
        return True
    try:
        import psutil

        created = datetime.fromtimestamp(psutil.Process(pid).create_time(), tz=UTC)
        recorded = datetime.fromisoformat(started_at)
        if recorded.tzinfo is None:
            recorded = recorded.replace(tzinfo=UTC)
    except Exception:  # noqa: BLE001 — no psutil / process gone / bad timestamp
        return True
    return abs((created - recorded).total_seconds()) <= tolerance_s


def wait_pid_gone(pid: int, timeout_s: float) -> bool:
    """Public wrapper: block until the pid is gone (or the timeout expires)."""
    return _wait_pid_gone(pid, timeout_s)


# ---------- status ----------


def status(state_dir: Path | str, *, bus_url: str | None = None) -> StatusResult:
    """Combine the record, the pid and the bus answer into one honest verdict."""
    state_dir = Path(state_dir)
    record = read_record(state_dir)
    if record is None or record.brain is None:
        return StatusResult(
            running=False, record=record, detail=f"no runtime record in {runtime_file(state_dir)}"
        )
    brain = record.brain
    alive = pid_alive(brain.pid)
    url = bus_url or brain.bus_url or "ws://127.0.0.1:7777"
    answer = bus_status(url) if alive else None
    host, _, port_text = url.rsplit("//", 1)[-1].rpartition(":")
    port_up = port_open(host or "127.0.0.1", int(port_text or 0)) if alive else False

    problems: list[str] = []
    if not alive:
        problems.append(f"pid {brain.pid} recorded but not running (stale record?)")
    elif answer is None:
        problems.append(f"pid {brain.pid} is alive but the bus does not answer on {url}")
    elif answer.get("pid") not in (None, brain.pid):
        problems.append(
            f"the bus answers with pid {answer.get('pid')}, not the recorded {brain.pid}"
        )

    running = alive and answer is not None
    ready = running and is_boot_complete(answer)
    if running and not ready:
        states = {
            w.get("name"): w.get("state")
            for w in (answer or {}).get("winglets", [])
            if isinstance(w, dict)
        }
        not_up = sorted(name for name, state in states.items() if state not in ("running",))
        problems.append(
            "the brain answers but has not finished booting"
            + (f" (not running: {', '.join(not_up)})" if not_up else "")
        )

    return StatusResult(
        running=running,
        record=record,
        answer=answer,
        pid_alive=alive,
        port_open=port_up,
        ready=ready,
        detail="running" if running and ready else "; ".join(problems),
        problems=problems,
    )


# ---------- logs ----------


def tail_log(path: Path | str, lines: int = 40) -> list[str]:
    """Last `lines` lines of a log file (empty when it does not exist yet)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.readlines()[-lines:]
    except FileNotFoundError:
        return []
