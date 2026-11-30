"""ExecutionSupervisor — lifecycle for per-account execution processes (Phase 9.E step 5).

Per the process model (decision A/B): one execution PROCESS per account × terminal,
each hosting that account's BrokerBridgeWinglet + its single MT5 connection. The
supervisor spawns / monitors / restarts those processes. It is a DEDICATED module
(not terminal_manager — that stays purely the MT5 *terminal* manager) but REUSES
terminal_manager's RestartPolicy / RestartTracker so the retry-budget behaviour is
identical and battle-tested.

CI-testability (decision #2): the supervisor talks to an injectable `ExecutionLauncher`
seam, never to subprocess directly. `FakeExecutionLauncher` (in-process, deterministic)
proves the lifecycle + restart logic in CI; `SubprocessExecutionLauncher` launches the
real `python -m scripts.execution_runner --account <id>` process. So the process-boundary
harness is fully tested before real MT5 (step 9) adds non-determinism.

Crash handling mirrors terminal_manager: dead handle → RestartTracker decides
RESTART_AFTER_DELAY (within budget) or STOP (budget exhausted → CRITICAL alert hook).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

from modules.terminal_manager.restart_policy import Action, RestartPolicy, RestartTracker

_log = logging.getLogger(__name__)


@runtime_checkable
class ExecutionHandle(Protocol):
    """A launched execution process (real subprocess or in-process fake)."""

    @property
    def account_id(self) -> str: ...

    def is_alive(self) -> bool: ...

    def terminate(self, *, timeout_s: float = 5.0) -> bool: ...


@runtime_checkable
class ExecutionLauncher(Protocol):
    """Seam: how the supervisor brings an account's execution process to life."""

    def launch(self, account_id: str) -> ExecutionHandle:
        """Start the execution process for `account_id`. Raises on failure."""
        ...


class _AccountState:
    """Per-account supervisor state."""

    def __init__(self, account_id: str, tracker: RestartTracker) -> None:
        self.account_id = account_id
        self.handle: ExecutionHandle | None = None
        self.tracker = tracker
        self.started_at: datetime | None = None
        self.stopped = False  # operator-stopped → monitor won't auto-restart

    @property
    def is_alive(self) -> bool:
        return self.handle is not None and self.handle.is_alive()


class ExecutionSupervisor:
    """Spawns + monitors + restarts one execution process per account.

    Same shape as terminal_manager.TerminalManager but for the execution layer.
    Callbacks (set by a winglet wrapper) publish bus events on state changes.
    """

    def __init__(
        self,
        account_ids: list[str],
        launcher: ExecutionLauncher,
        *,
        restart_policy: RestartPolicy | None = None,
        monitor_interval_s: float = 5.0,
    ) -> None:
        policy = restart_policy or RestartPolicy()
        self.launcher = launcher
        self.monitor_interval_s = monitor_interval_s
        self._accounts: dict[str, _AccountState] = {
            aid: _AccountState(aid, RestartTracker(policy=policy)) for aid in account_ids
        }
        self._monitor_task: asyncio.Task | None = None  # type: ignore[type-arg]
        self._stop_event = asyncio.Event()
        # Callbacks (async): set by the winglet wrapper to emit bus events.
        self.on_spawned = None  # async (account_id) -> None
        self.on_crashed = None  # async (account_id, retry_count) -> None
        self.on_giving_up = None  # async (account_id) -> None

    # ---------- Public API ----------

    async def start_all(self) -> None:
        for account_id in list(self._accounts):
            await self.spawn(account_id)
        self._monitor_task = asyncio.create_task(
            self._monitor_loop(), name="execution-supervisor-monitor"
        )

    async def stop_all(self) -> None:
        self._stop_event.set()
        if self._monitor_task is not None:
            self._monitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._monitor_task
            self._monitor_task = None
        for state in self._accounts.values():
            state.stopped = True
            if state.handle is not None:
                with contextlib.suppress(Exception):
                    state.handle.terminate()
                state.handle = None

    async def spawn(self, account_id: str) -> None:
        state = self._require(account_id)
        if state.is_alive:
            return
        state.stopped = False
        handle = await asyncio.to_thread(self.launcher.launch, account_id)
        state.handle = handle
        state.started_at = datetime.now(tz=UTC)
        state.tracker.record_spawn(state.started_at)
        if self.on_spawned is not None:
            with contextlib.suppress(Exception):
                await self.on_spawned(account_id)
        _log.info("ExecutionSupervisor spawned %s", account_id)

    def status(self) -> dict[str, dict]:
        return {
            aid: {
                "alive": s.is_alive,
                "stopped": s.stopped,
                "consecutive_crashes": s.tracker.consecutive_crashes,
                "started_at": s.started_at.isoformat() if s.started_at else None,
            }
            for aid, s in self._accounts.items()
        }

    # ---------- Monitor loop (mirrors terminal_manager) ----------

    async def _monitor_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                for account_id, state in list(self._accounts.items()):
                    await self._tick_one(account_id, state)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.monitor_interval_s)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            _log.exception("ExecutionSupervisor monitor loop crashed: %s", e)

    async def _tick_one(self, account_id: str, state: _AccountState) -> None:
        if state.stopped or state.handle is None:
            return
        if state.is_alive:
            return
        # Process died — record + decide
        _log.warning("Execution process %s died", account_id)
        state.handle = None
        decision = state.tracker.record_crash()
        if self.on_crashed is not None:
            with contextlib.suppress(Exception):
                await self.on_crashed(account_id, decision.retry_count)

        if decision.action == Action.RESTART_AFTER_DELAY:
            await asyncio.sleep(decision.delay_s)
            with contextlib.suppress(Exception):
                await self.spawn(account_id)
        elif decision.action == Action.STOP:
            _log.error(
                "Execution process %s exceeded retry budget (%d) — giving up",
                account_id,
                decision.retry_count,
            )
            state.stopped = True
            if self.on_giving_up is not None:
                with contextlib.suppress(Exception):
                    await self.on_giving_up(account_id)

    # ---------- Helpers ----------

    def _require(self, account_id: str) -> _AccountState:
        if account_id not in self._accounts:
            raise KeyError(f"Unknown account_id {account_id!r}")
        return self._accounts[account_id]
