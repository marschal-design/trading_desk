"""Strategy lifecycle orchestrator.

Hosts N strategy instances as in-process tasks (Phase 4 design decision
2026-05-11). Dispatches events (candle, news, crisis, config update),
persists state.json atomically, manages instance start/stop lifecycle.

Separation of concerns:
  - StrategyOrchestrator (this file): in-process lifecycle + dispatch +
    state persistence. NO bus client awareness.
  - BusOrchestrator (later): adapter that subscribes bus topics +
    translates to orchestrator.dispatch_* calls. Decouples test path
    from real bus.

Crash recovery: on start_instance, the orchestrator loads state.json
(with prev fallback). If state has open_positions_count > 0, the strategy
needs broker reconciliation — orchestrator logs WARNING; account_handle
implementation (Phase 4 step 5+) does the actual reconcile.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .state_io import load_state_with_fallback, save_state_atomic

if TYPE_CHECKING:
    from modules.candle_importer.models import Bar

    from .account_handle import AccountHandle
    from .strategy_base import StrategyBase

_log = logging.getLogger(__name__)


@dataclass
class LiveInstance:
    """One running strategy instance under orchestrator control."""

    instance_id: str
    strategy: StrategyBase
    state_path: Path
    started_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    last_heartbeat: dict[str, Any] = field(default_factory=dict)
    needs_reconcile: bool = False
    # Set True on start if restored state suggests open positions exist


class OrchestratorError(Exception):
    """Lifecycle violation — unknown instance, double-start, etc."""


class StrategyOrchestrator:
    """In-process host for strategy instances.

    Usage:
        orch = StrategyOrchestrator()
        orch.start_instance(
            instance_id="dummy.9999.demo1.run1",
            strategy=DummyStrategy(instance_path),
            account_handle=handle,
            state_path=instance_path / "state.json",
        )
        orch.dispatch_candle("dummy.9999.demo1.run1", bar)
        orch.tick_heartbeats()
        orch.stop_instance("dummy.9999.demo1.run1")
    """

    def __init__(
        self,
        *,
        on_instance_started: Callable[[str, LiveInstance], None] | None = None,
        on_instance_stopped: Callable[[str], None] | None = None,
        on_state_persisted: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self._instances: dict[str, LiveInstance] = {}
        self._on_instance_started = on_instance_started
        self._on_instance_stopped = on_instance_stopped
        self._on_state_persisted = on_state_persisted

    # ---------- Lifecycle ----------

    def start_instance(
        self,
        *,
        instance_id: str,
        strategy: StrategyBase,
        account_handle: AccountHandle,
        state_path: Path,
    ) -> LiveInstance:
        """Initialize + start a strategy instance. Restores state.json if
        present (cascade through state.prev.json).
        """
        if instance_id in self._instances:
            raise OrchestratorError(f"Instance already running: {instance_id}")

        # Init first (strategy reads config, sets default state)
        if not strategy.init():
            raise OrchestratorError(f"strategy.init() returned False for {instance_id}")

        # Restore state on TOP of init defaults (cascade through state.prev.json)
        restored = load_state_with_fallback(state_path)
        needs_reconcile = False
        if restored is not None:
            restored.pop("_meta", None)
            strategy.state.update(restored)
            # Reconcile flag: strategy state had an open position (ticket set)
            # or doctrine field open_positions_count > 0
            if restored.get("open_ticket") or restored.get("open_positions_count", 0) > 0:
                needs_reconcile = True
                _log.warning(
                    "Instance %s restored with open positions; needs broker reconcile",
                    instance_id,
                )

        # Start with handle attached
        if not strategy.start(account_handle):
            raise OrchestratorError(f"strategy.start() returned False for {instance_id}")

        live = LiveInstance(
            instance_id=instance_id,
            strategy=strategy,
            state_path=state_path,
            started_at=datetime.now(tz=UTC),
            needs_reconcile=needs_reconcile,
        )
        self._instances[instance_id] = live
        _log.info("Started instance %s", instance_id)
        if self._on_instance_started is not None:
            try:
                self._on_instance_started(instance_id, live)
            except Exception as e:  # noqa: BLE001
                _log.warning("on_instance_started callback raised: %s", e)
        return live

    def stop_instance(self, instance_id: str) -> None:
        """Graceful stop — calls strategy.stop() + persists final state."""
        live = self._require(instance_id)
        try:
            live.strategy.stop()
        except Exception as e:  # noqa: BLE001
            _log.warning("strategy.stop() raised for %s: %s", instance_id, e)
        self._persist_state(live)
        del self._instances[instance_id]
        _log.info("Stopped instance %s", instance_id)
        if self._on_instance_stopped is not None:
            try:
                self._on_instance_stopped(instance_id)
            except Exception as e:  # noqa: BLE001
                _log.warning("on_instance_stopped callback raised: %s", e)

    def kill_instance(self, instance_id: str) -> None:
        """Emergency kill — calls strategy.kill() (closes positions), persists state."""
        live = self._require(instance_id)
        try:
            live.strategy.kill()
        except Exception as e:  # noqa: BLE001
            _log.warning("strategy.kill() raised for %s: %s", instance_id, e)
        self._persist_state(live)
        del self._instances[instance_id]
        _log.info("Killed instance %s", instance_id)
        if self._on_instance_stopped is not None:
            try:
                self._on_instance_stopped(instance_id)
            except Exception as e:  # noqa: BLE001
                _log.warning("on_instance_stopped callback raised: %s", e)

    # ---------- Event dispatch ----------

    def dispatch_candle(self, instance_id: str, candle: Bar) -> None:
        live = self._require(instance_id)
        self._safe_call(live, "on_candle", candle)

    def dispatch_news(self, instance_id: str, event: Any) -> None:
        live = self._require(instance_id)
        self._safe_call(live, "on_news_event", event)

    def dispatch_position_update(self, instance_id: str, position: Any) -> None:
        live = self._require(instance_id)
        self._safe_call(live, "on_position_update", position)

    def dispatch_crisis(self, mode: str) -> None:
        """Crisis flows to ALL instances. Orchestrator owns the broadcast;
        strategies don't subscribe directly (Phase 4 design decision).
        """
        for live in list(self._instances.values()):
            self._safe_call(live, "on_crisis", mode)
        # If kill_all, instances may have called their own kill() — but they
        # don't remove themselves; we leave that to explicit stop_instance.
        # State is persisted via tick_heartbeats() loop in production.

    def dispatch_config_update(self, instance_id: str, diff: dict[str, Any]) -> bool:
        """Hot-reload bucket-B params. Returns False if strategy rejected
        (e.g. bucket-A override attempt).
        """
        live = self._require(instance_id)
        try:
            return bool(live.strategy.update_config(diff))
        except Exception as e:  # noqa: BLE001
            _log.warning("update_config raised for %s: %s", instance_id, e)
            return False

    # ---------- Heartbeat + state persistence ----------

    def tick_heartbeats(self) -> dict[str, dict[str, Any]]:
        """Call heartbeat() on every instance, persist state.json. Returns
        dict of instance_id → heartbeat payload.

        Should be called periodically (every ~30s in production per
        doctrine §4) by the orchestrator's host winglet event loop.
        """
        now = datetime.now(tz=UTC)
        out: dict[str, dict[str, Any]] = {}
        for live in self._instances.values():
            try:
                hb = live.strategy.heartbeat()
            except Exception as e:  # noqa: BLE001
                _log.warning("heartbeat raised for %s: %s", live.instance_id, e)
                hb = {"status": "error", "error": str(e)}
            live.last_heartbeat = hb
            live.last_heartbeat_at = now
            self._persist_state(live)
            out[live.instance_id] = hb
        return out

    # ---------- Introspection ----------

    def list_instances(self) -> list[str]:
        return list(self._instances.keys())

    def get(self, instance_id: str) -> LiveInstance:
        return self._require(instance_id)

    def has(self, instance_id: str) -> bool:
        return instance_id in self._instances

    # ---------- Internals ----------

    def _require(self, instance_id: str) -> LiveInstance:
        if instance_id not in self._instances:
            raise OrchestratorError(f"Unknown instance: {instance_id}")
        return self._instances[instance_id]

    def _persist_state(self, live: LiveInstance) -> None:
        try:
            state = live.strategy.get_state()
        except Exception as e:  # noqa: BLE001
            _log.warning("get_state raised for %s: %s", live.instance_id, e)
            return
        if self._on_state_persisted is not None:
            try:
                self._on_state_persisted(live.instance_id, dict(state))
            except Exception as e:  # noqa: BLE001
                _log.warning("on_state_persisted callback raised: %s", e)
        state["_meta"] = {
            "instance_id": live.instance_id,
            "saved_at_utc": datetime.now(tz=UTC).isoformat(),
            "monotonic_ns": time.monotonic_ns(),
        }
        try:
            save_state_atomic(state, live.state_path)
        except OSError as e:
            _log.warning("save_state_atomic failed for %s: %s", live.instance_id, e)

    def _safe_call(self, live: LiveInstance, method: str, *args: Any) -> None:
        try:
            getattr(live.strategy, method)(*args)
        except Exception as e:  # noqa: BLE001
            _log.warning("%s raised on %s: %s", method, live.instance_id, e)
