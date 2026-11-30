"""ExecutionLauncher implementations (Phase 9.E step 5).

FakeExecutionLauncher       — in-process, deterministic. Spawns nothing; returns a
                              handle whose liveness is a flag the test flips. Proves
                              the supervisor's lifecycle + restart logic in CI without
                              real OS processes.
SubprocessExecutionLauncher — launches the real per-account execution process
                              (`python -m scripts.execution_runner --account <id>`),
                              tracked via psutil (same pattern as terminal_manager's
                              TerminalHandle). Used in production / the 9.G real test.
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import sys
from pathlib import Path

import psutil

from errors.taxonomy import SafetyCriticalError

_log = logging.getLogger(__name__)


class ExecutionLaunchError(SafetyCriticalError):
    """Failed to launch an execution process."""


# ---------- Fake (CI) ----------


class FakeExecutionHandle:
    """In-process handle. `alive` is a plain flag tests/supervisor toggle."""

    def __init__(self, account_id: str) -> None:
        self._account_id = account_id
        self.alive = True
        self.terminated = False

    @property
    def account_id(self) -> str:
        return self._account_id

    def is_alive(self) -> bool:
        return self.alive

    def terminate(self, *, timeout_s: float = 5.0) -> bool:
        self.alive = False
        self.terminated = True
        return True

    # test helper: simulate a crash
    def kill_for_test(self) -> None:
        self.alive = False


class FakeExecutionLauncher:
    """Deterministic launcher for CI. Records launches; returns FakeExecutionHandle.

    `fail_accounts` makes launch() raise for those account_ids (failure-path tests).
    Keeps the latest handle per account so tests can flip liveness to drive the monitor.
    """

    def __init__(self, *, fail_accounts: set[str] | None = None) -> None:
        self.fail_accounts = fail_accounts or set()
        self.launched: list[str] = []
        self.handles: dict[str, FakeExecutionHandle] = {}

    def launch(self, account_id: str) -> FakeExecutionHandle:
        if account_id in self.fail_accounts:
            raise ExecutionLaunchError(
                "fake launch failure (injected)", context={"account_id": account_id}
            )
        self.launched.append(account_id)
        handle = FakeExecutionHandle(account_id)
        self.handles[account_id] = handle
        return handle


# ---------- Real subprocess (production) ----------


class SubprocessExecutionHandle:
    """Tracks a real execution subprocess via psutil (mirrors TerminalHandle)."""

    def __init__(self, account_id: str, proc: subprocess.Popen) -> None:
        self._account_id = account_id
        self.popen = proc
        self.pid = proc.pid

    @property
    def account_id(self) -> str:
        return self._account_id

    def is_alive(self) -> bool:
        if self.pid <= 0:
            return False
        try:
            p = psutil.Process(self.pid)
            return p.status() not in (psutil.STATUS_DEAD, psutil.STATUS_ZOMBIE)
        except psutil.NoSuchProcess:
            return False
        except psutil.AccessDenied:
            return True  # fail-safe: assume alive

    def terminate(self, *, timeout_s: float = 5.0) -> bool:
        try:
            p = psutil.Process(self.pid)
            p.terminate()
            try:
                p.wait(timeout=timeout_s)
                return True
            except psutil.TimeoutExpired:
                p.kill()
                with contextlib.suppress(psutil.TimeoutExpired):
                    p.wait(timeout=2.0)
                return True
        except psutil.NoSuchProcess:
            return True


class SubprocessExecutionLauncher:
    """Launches `python -m scripts.execution_runner --account <id> [--bus-url ...]`.

    The runner (scripts/execution_runner.py) boots ONE BrokerBridgeWinglet for that
    account with its own MT5 connection, connecting to the same bus. One process per
    account × terminal — MT5's one-init-per-process rule + fault isolation hold.
    """

    def __init__(
        self,
        *,
        bus_url: str,
        code_root: Path | None = None,
        log_dir: Path | None = None,
        mock: bool = False,
        gate_secret: str | None = None,
    ) -> None:
        self.bus_url = bus_url
        self.code_root = code_root or Path(__file__).resolve().parents[2]  # desk/code
        # Per-account log files (instead of DEVNULL) so a hung/failed execution process
        # is diagnosable. Default: desk/state/logs/execution_<account>.log.
        self.log_dir = log_dir or (self.code_root.parent / "state" / "logs")
        self.mock = mock  # pass --mock to the runner (supervised harness without MT5)
        # Gate ticket secret (audit C3): the bridge refuses a signal without a valid
        # ticket, so the runner must get the same value this brain minted with.
        self.gate_secret = gate_secret

    def launch(self, account_id: str) -> SubprocessExecutionHandle:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_dir / f"execution_{account_id}.log"
        logf = log_path.open("a", encoding="utf-8")
        cmd = [
            sys.executable,
            "-m",
            "scripts.execution_runner",
            "--account",
            account_id,
            "--bus-url",
            self.bus_url,
        ]
        if self.mock:
            cmd.append("--mock")
        env = dict(os.environ)
        if self.gate_secret:
            env["DESK_GATE_SECRET"] = self.gate_secret
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(self.code_root),
                stdout=logf,
                stderr=subprocess.STDOUT,
                env=env,
            )
        except OSError as e:
            raise ExecutionLaunchError(
                f"execution process spawn failed for {account_id}: {e}",
                context={"account_id": account_id},
                cause=e,
            ) from e
        _log.info("Launched execution process %s pid=%d", account_id, proc.pid)
        return SubprocessExecutionHandle(account_id, proc)
