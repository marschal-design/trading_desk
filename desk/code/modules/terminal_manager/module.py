"""TerminalManager module — orchestrates MT5 process lifecycle.

Holds per-account state (PID, restart tracker), wraps spawn/monitor/
restart_policy primitives. Bus-facing winglet code in winglet.py.

terminal-manager owns the OS-level MT5 PROCESS lifecycle.
Strategy winglets own the MT5 API CONNECTIONS (per-process global state
in MetaTrader5 package). This separation is intentional — keeps
terminal-manager simple + parallelizable.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .restart_policy import Action, RestartPolicy, RestartTracker
from .spawner import (
    SpawnError,
    TerminalConfig,
    TerminalHandle,
    spawn_mt5,
    terminate_mt5,
)
from .terminal_paths import ACCOUNT_IDS, mt5_home

_log = logging.getLogger(__name__)


@dataclass
class TerminalState:
    """Per-account runtime state. Mutated by TerminalManager only."""

    config: TerminalConfig
    handle: TerminalHandle | None = None
    started_at: datetime | None = None
    tracker: RestartTracker = field(default_factory=RestartTracker)
    crisis_paused: bool = False  # set when crisis kicked, cleared on resume

    @property
    def pid(self) -> int | None:
        return self.handle.pid if self.handle is not None else None

    @property
    def is_alive(self) -> bool:
        return self.handle is not None and self.handle.is_alive()


class TerminalManager:
    """Orchestrates spawn + monitor + restart for one or more MT5 instances."""

    def __init__(
        self,
        configs: list[TerminalConfig],
        *,
        restart_policy: RestartPolicy | None = None,
        monitor_interval_s: float = 10.0,
        fork_wait_s: float = 4.0,
    ) -> None:
        policy = restart_policy or RestartPolicy()
        self.terminals: dict[str, TerminalState] = {
            c.account_id: TerminalState(config=c, tracker=RestartTracker(policy=policy))
            for c in configs
        }
        self.monitor_interval_s = monitor_interval_s
        self.fork_wait_s = fork_wait_s
        self._monitor_task: asyncio.Task | None = None  # type: ignore[type-arg]
        self._stop_event = asyncio.Event()
        self._restart_tasks: dict[str, asyncio.Task] = {}  # type: ignore[type-arg]
        # Callbacks: (account_id, decision) → coroutine
        # Set by winglet to publish events on the bus when state changes
        self.on_spawned: callable | None = None  # async (account_id, pid) -> None
        self.on_crashed: callable | None = None  # async (account_id, decision) -> None
        self.on_giving_up: callable | None = None  # async (account_id) -> None

    # ---------- Public API ----------

    async def start_all(self) -> None:
        """Spawn every configured terminal + start monitor loop."""
        for account_id in list(self.terminals):
            await self.spawn(account_id)
        self._monitor_task = asyncio.create_task(
            self._monitor_loop(), name="terminal-manager-monitor"
        )

    async def stop_all(self) -> None:
        """Terminate all spawned terminals + stop monitor."""
        self._stop_event.set()
        if self._monitor_task is not None:
            self._monitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._monitor_task
            self._monitor_task = None
        for task in list(self._restart_tasks.values()):
            task.cancel()
        self._restart_tasks.clear()

        for account_id, state in self.terminals.items():
            if state.handle is not None:
                try:
                    stopped = terminate_mt5(state.handle)
                except Exception as e:  # noqa: BLE001
                    _log.warning("terminate %s failed: %s", account_id, e)
                    stopped = False
                if stopped:
                    state.handle = None
                else:
                    # Keep tracking it: an MT5 that survived kill() is still
                    # trading, and dropping the handle hid it forever (audit M19).
                    _log.error(
                        "terminal %s (pid=%s) survived termination — still tracked",
                        account_id,
                        state.pid,
                    )

    async def spawn(self, account_id: str) -> None:
        """Spawn one terminal. Records start time + updates restart tracker."""
        state = self._require(account_id)
        if state.is_alive:
            _log.info("Terminal %s already alive (pid=%d)", account_id, state.pid)
            return
        # Spawn (blocking; includes fork-discovery wait — runs in thread)
        handle = await asyncio.to_thread(spawn_mt5, state.config, fork_wait_s=self.fork_wait_s)
        state.handle = handle
        state.started_at = datetime.now(tz=UTC)
        state.tracker.record_spawn(state.started_at)
        if self.on_spawned is not None:
            try:
                await self.on_spawned(account_id, handle.pid)
            except Exception as e:  # noqa: BLE001
                _log.warning("on_spawned callback raised: %s", e)

    async def kick_credentials(self) -> None:
        """Crisis kick: terminate ALL MT5 processes + mark all paused.

        Called on `crisis.activated` with mode `kick_credentials` or
        `nuclear`. While paused, monitor loop won't auto-restart.
        Resume requires manual restart() per account or stop+start cycle.
        """
        _log.warning("Crisis kick_credentials: terminating all MT5 terminals")
        for account_id, state in self.terminals.items():
            state.crisis_paused = True
            if state.handle is not None:
                try:
                    terminate_mt5(state.handle)
                except Exception as e:  # noqa: BLE001
                    _log.warning("crisis terminate %s failed: %s", account_id, e)
                state.handle = None

    async def resume(self, account_id: str) -> None:
        """Clear crisis_paused flag for an account + (re)spawn it."""
        state = self._require(account_id)
        state.crisis_paused = False
        state.tracker.reset()
        await self.spawn(account_id)

    def status(self) -> dict[str, dict]:
        """Snapshot of all terminals for diagnostics + UI."""
        return {
            aid: {
                "pid": s.pid,
                "alive": s.is_alive,
                "started_at": s.started_at.isoformat() if s.started_at else None,
                "consecutive_crashes": s.tracker.consecutive_crashes,
                "crisis_paused": s.crisis_paused,
                "exe_path": str(s.config.exe_path),
            }
            for aid, s in self.terminals.items()
        }

    # ---------- Monitor loop ----------

    async def _monitor_loop(self) -> None:
        while not self._stop_event.is_set():
            for account_id, state in list(self.terminals.items()):
                try:
                    await self._tick_one(account_id, state)
                except Exception as e:  # noqa: BLE001 — one bad account must not
                    # disable auto-restart for every other terminal (audit M19).
                    _log.warning("monitor tick for %s failed: %s", account_id, e)
            # Sleep with early exit on stop
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.monitor_interval_s)

    async def _tick_one(self, account_id: str, state: TerminalState) -> None:
        if state.crisis_paused:
            return
        if state.handle is None:
            return  # never started, leave alone
        if state.is_alive:
            return  # healthy

        # Process is dead — record crash + decide
        _log.warning("Terminal %s crashed (pid=%d)", account_id, state.pid)
        state.handle = None  # release Popen handle
        decision = state.tracker.record_crash()

        if self.on_crashed is not None:
            try:
                await self.on_crashed(account_id, decision)
            except Exception as e:  # noqa: BLE001
                _log.warning("on_crashed callback raised: %s", e)

        if decision.action == Action.RESTART_AFTER_DELAY:
            _log.info(
                "Restarting %s after %.1fs (attempt %d/%d)",
                account_id,
                decision.delay_s,
                decision.retry_count,
                state.tracker.policy.max_retries,
            )
            # Schedule instead of sleeping in the tick: a sleeping tick blocked
            # every other account's health check (audit M19).
            self._schedule_restart(account_id, decision.delay_s)
        elif decision.action == Action.STOP:
            _log.error(
                "Terminal %s exceeded retry budget (%d crashes); giving up",
                account_id,
                decision.retry_count,
            )
            if self.on_giving_up is not None:
                try:
                    await self.on_giving_up(account_id)
                except Exception as e:  # noqa: BLE001
                    _log.warning("on_giving_up callback raised: %s", e)

    # ---------- Helpers ----------

    def _schedule_restart(self, account_id: str, delay_s: float) -> None:
        existing = self._restart_tasks.get(account_id)
        if existing is not None and not existing.done():
            return  # already queued

        async def _later() -> None:
            try:
                await asyncio.sleep(delay_s)
                if self._stop_event.is_set():
                    return
                await self.spawn(account_id)
            except SpawnError as e:
                _log.error("Respawn %s failed: %s", account_id, e)
            except asyncio.CancelledError:
                raise
            finally:
                self._restart_tasks.pop(account_id, None)

        self._restart_tasks[account_id] = asyncio.create_task(
            _later(), name=f"terminal-restart-{account_id}"
        )

    def _require(self, account_id: str) -> TerminalState:
        if account_id not in self.terminals:
            raise KeyError(f"Unknown account_id {account_id!r}")
        return self.terminals[account_id]


def discover_default_terminal_paths() -> dict[str, Path]:
    """Scan the MT5 terminals base dir for per-account terminal folders.

    The layout (v2) is `<mt5_home>/<account_id>/terminal64.exe`. The base dir is
    resolved by `mt5_home()` (env var -> persisted config -> in-project default).
    Returns mapping account_id -> exe_path for every account folder present.
    """
    base = mt5_home()
    if not base.exists():
        return {}
    out: dict[str, Path] = {}
    for account_id in ACCOUNT_IDS:
        exe = base / account_id / "terminal64.exe"
        if exe.is_file():
            out[account_id] = exe
    return out
