"""OrchestratorWinglet â€” bus interface to StrategyOrchestrator.

Wraps the in-process StrategyOrchestrator + PaperAccountHandles. Bridges
bus topics to in-process dispatch calls; bridges in-process events
(trade open/close, state change) back to bus publishes.

Per BUS_TOPICS.md:
  - SUBSCRIBES `candles.<instrument>.<tf>` â†’ routes to paper handle's
    on_candle (SL/TP detection) + orchestrator.dispatch_candle (strategy)
  - SUBSCRIBES `crisis.*` â†’ orchestrator.dispatch_crisis to all instances
  - SUBSCRIBES `config.update.<instance_id>` â†’ dispatch_config_update
  - PUBLISHES `strategy.trade_opened.<instance_id>` after each fill
  - PUBLISHES `strategy.trade_closed.<instance_id>` after each close
  - PUBLISHES `strategy.state.<instance_id>` after state persist
  - PUBLISHES `strategy.heartbeat.<instance_id>` periodic

NOTE: paper-trader's fill engine is co-located in this winglet for MVP.
The dedicated `paper-trader` winglet (separate process) is MUSTDO post-MVP.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import logging
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from bus.message import MessageEnvelope
from bus.rpc import (
    ERR_BAD_REQUEST,
    ERR_DENIED,
    ERR_INTERNAL,
    ERR_NOT_FOUND,
)
from modules.risk import DEFAULT_RISK_BASE_USD, RiskGovernor, resolve_risk_pct
from winglets.base import BaseWinglet

from .account_handle import (
    AccountInfo,
    CloseEvent,
    Direction,
    FillEvent,
    ModifyAckEvent,
    NewsEvent,
    OrderModifyAckEvent,
    PartialCloseEvent,
    RejectedSignal,
)
from .bus_account_handle import BusAccountHandle
from .claude_consult import ClaudeConsultRunner, ConsultConfig
from .orchestrator import LiveInstance, StrategyOrchestrator

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

    from modules.paper_trader import CostModel
    from modules.prop_demo_manager.manager import PropDemoManager

    from .account_handle import AccountHandle
    from .loader import LoadedTemplate, TemplateLoader
    from .strategy_base import StrategyBase

_log = logging.getLogger(__name__)


def _rescan_root(cfg: SpawnConfig) -> Path:
    """The folder `strategy.rescan_templates` re-reads.

    Explicit `templates_root` wins. Otherwise the shared parent of the configured
    template folders â€” so a deployment manifest rescans *its* tree, not the bundled
    one. With no templates configured at all there is nothing to derive from, and the
    bundled `desk/strategies` is the folder an import is meant for.
    """
    if cfg.templates_root is not None:
        return cfg.templates_root
    parents = {folder.parent for folder in cfg.template_dirs.values()}
    if len(parents) == 1:
        return parents.pop()
    from .bundled import strategies_root

    return strategies_root()


@dataclass(frozen=True)
class SpawnConfig:
    """Optional config that enables `strategy.spawn_request` handling in the
    OrchestratorWinglet. When None, spawn requests are ignored (test-only flow).

    Phase 7+ (P5): `cache_engine` enables Claude consult plumbing. When set,
    spawned strategies that declare `claude_consults.<type>.enabled=true` in
    their default_config.json get a ClaudeConsultRunner injected post-instantiation
    so `self.claude_consult(setup)` calls work. When None, all consults
    fall back to fallback_disabled approve.

    Phase 7+ sub-7L (audit fix SEC1): `prop_demo_manager` enables the FTMO
    compliance gate (weekend close, daily DD, news restriction, crisis lock)
    on every place_order from spawned strategies. When None, no compliance
    gate runs â€” acceptable for unit tests only. Production deployments MUST
    pass a real PropDemoManager to satisfy FTMO + propfirm rules.
    """

    template_loader: TemplateLoader
    template_dirs: dict[str, Path]  # strategy_id â†’ template folder
    instance_root: Path
    platform_engine: Engine
    journals_engine: Engine
    cost_model: CostModel
    initial_balance: float = 10000.0
    # Where templates are imported from (the folder a user drops a template into).
    # `strategy.rescan_templates` re-reads this; None = derived from `template_dirs`
    # (see `_rescan_root`), because that is the tree the brain can actually spawn from.
    templates_root: Path | None = None
    # HMAC secret for the gate ticket on every published order. None = no ticket
    # (unit tests). Production brains generate one per boot and hand the same value
    # to the executors, so they can refuse signals the gate never approved.
    gate_secret: str | None = None
    cache_engine: Engine | None = None
    prop_demo_manager: PropDemoManager | None = None
    # Phase 10 (#15) â€” when set, the platform sizes every spawned instance's orders
    # centrally from risk% (gatekeeper). When None, strategies' order.lots pass
    # through (legacy/paper-pilot/tests until deliberately opted in).
    risk_governor: RiskGovernor | None = None


class OrchestratorWinglet(BaseWinglet):
    """Hosts in-process StrategyOrchestrator + per-instance BusAccountHandles.

    Phase 6d.5: paper-trader split-off â€” the orchestrator NO LONGER owns the
    fill engine or paper handles. Instead:
      - Strategies publish signals via BusAccountHandle (which publishes to bus).
      - PaperTraderWinglet receives signals, executes fills, publishes
        strategy.trade_opened/closed events.
      - Orchestrator subscribes those events + routes them back to the owning
        strategy via strategy.on_position_update.

    Test injects instances via `register_instance`; production goes through
    the spawn_request flow which builds the BusAccountHandle automatically.
    """

    name = "strategy-orchestrator"

    def __init__(
        self,
        *,
        bus_url: str = "ws://127.0.0.1:7777",
        heartbeat_publish_interval_s: float = 30.0,
        spawn_config: SpawnConfig | None = None,
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.orchestrator = StrategyOrchestrator(
            on_instance_started=self._on_instance_started_sync,
            on_instance_stopped=self._on_instance_stopped_sync,
            on_state_persisted=self._on_state_persisted_sync,
        )
        # (instrument, timeframe) tuples per instance â€” only matching candles
        # are dispatched to strategy.on_candle. Phase 7c (P6): per-TF filter.
        # If `timeframes` is empty/None at register-time, all timeframes for
        # the instrument are accepted (legacy behavior).
        self._instance_subscriptions: dict[str, set[tuple[str, str]]] = {}
        # Phase 9.D: latest bar OPEN time seen per instrument. The compliance
        # gate's `when` reads this (replay â†’ historical bar time; live â†’ â‰ˆnow),
        # so weekend/news/staleness checks are correct during replay. Wall-clock
        # is the fallback before any bar for the instrument has arrived.
        self._latest_bar_time: dict[str, datetime] = {}
        # Legacy view â€” kept for any external code that inspects this attr.
        # Derived from _instance_subscriptions; both stay in sync.
        self._instance_instruments: dict[str, set[str]] = {}
        # Per-instance BusAccountHandle â€” built either by register_instance
        # (tests) or by the spawn_request handler (production). The orchestrator
        # routes trade_opened/closed events into these handles + their owning
        # strategies' on_position_update methods.
        self._handles: dict[str, BusAccountHandle] = {}
        # (topic, payload) tuples awaiting publish
        self._publish_queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
        self._publisher_task: asyncio.Task | None = None
        self._heartbeat_publish_task: asyncio.Task | None = None
        # Phase 7+ sub-7L (audit fix SEC4) â€” janitor that evicts expired
        # Claude consult cache rows. Privacy boundary: full prompts/responses
        # live ONLY in cache.db.claude_consult_cache; TTL eviction is the
        # mechanism that ensures they don't outlive their expiry.
        self._cache_janitor_task: asyncio.Task | None = None
        self.cache_janitor_interval_s: float = 3600.0  # 1h sweep
        self.heartbeat_publish_interval_s = heartbeat_publish_interval_s
        self.spawn_config = spawn_config
        # Phase 7+ (P5) â€” Claude consult runner is a singleton shared across
        # all spawned instances on this winglet. Built lazily when a SpawnConfig
        # with cache_engine is provided. Audit publish goes through our queue
        # so the redacted logs.audit row hits the bus.
        self._consult_runner: ClaudeConsultRunner | None = None
        if spawn_config is not None and spawn_config.cache_engine is not None:
            self._consult_runner = ClaudeConsultRunner(
                cache_engine=spawn_config.cache_engine,
                audit_publisher=self._enqueue_publish,
            )

    # ---------- Public registration ----------

    def register_instance(
        self,
        *,
        instance_id: str,
        strategy: StrategyBase,
        account_handle: AccountHandle,
        state_path: Path,
        instruments: list[str],
        timeframes: list[str] | None = None,
    ) -> LiveInstance:
        """Bind an instance into the winglet.

        Phase 6d.5: `paper_handle` parameter dropped â€” PaperTraderWinglet
        now owns the fill engine + writes Trade rows. The orchestrator's
        responsibility is reduced to: route candles to strategies, route
        trade_opened/closed bus events back into strategy.on_position_update,
        and keep BusAccountHandle position caches in sync.

        Phase 7c (P6): `timeframes` parameter added (default None = accept
        all timeframes for the instrument, legacy behavior). When provided,
        only candles whose (symbol, timeframe) matches are dispatched.
        """
        self._set_subscriptions(instance_id, instruments, timeframes)
        # Track the handle if it's a BusAccountHandle â€” used to update the
        # local position cache on bus events.
        if isinstance(account_handle, BusAccountHandle):
            self._handles[instance_id] = account_handle
        live = self.orchestrator.start_instance(
            instance_id=instance_id,
            strategy=strategy,
            account_handle=account_handle,
            state_path=state_path,
        )
        self._set_instance_status(instance_id, "running")
        return live

    def _set_instance_status(self, instance_id: str, status: str) -> None:
        """Mirror the live state into `platform.db.instances.status`.

        That column is what the cockpit shows and what strategy-grouping queries
        (`Instance.status == "running"`). It used to be written once at spawn and
        never updated, so a running instance kept saying "stopped" and grouping
        never matched anything. Best-effort: a DB hiccup must not break lifecycle.
        """
        engine = self.spawn_config.platform_engine if self.spawn_config else None
        if engine is None:
            return
        from sqlalchemy.orm import Session as _Session

        from db.models import Instance as _Instance

        try:
            with _Session(engine) as session:
                row = session.get(_Instance, instance_id)
                if row is None or row.status == status:
                    return
                row.status = status
                session.commit()
        except Exception as exc:  # noqa: BLE001 â€” observability only
            _log.warning("could not persist status %s for %s: %s", status, instance_id, exc)

    def _reconcile_instance_status(self) -> None:
        """Clear stale "running" rows at boot â€” nothing runs until it is started."""
        engine = self.spawn_config.platform_engine if self.spawn_config else None
        if engine is None:
            return
        from sqlalchemy import select as _select
        from sqlalchemy.orm import Session as _Session

        from db.models import Instance as _Instance

        try:
            with _Session(engine) as session:
                rows = (
                    session.execute(_select(_Instance).where(_Instance.status != "stopped"))
                    .scalars()
                    .all()
                )
                for row in rows:
                    _log.info(
                        "clearing stale status %r on %s (fresh boot)",
                        row.status,
                        row.instance_id,
                    )
                    row.status = "stopped"
                session.commit()
        except Exception as exc:  # noqa: BLE001 â€” observability only
            _log.warning("could not reconcile instance status at boot: %s", exc)

    def _set_subscriptions(
        self,
        instance_id: str,
        instruments: list[str],
        timeframes: list[str] | None,
    ) -> None:
        """Populate `_instance_subscriptions` (set[(instrument, timeframe)])
        + the legacy `_instance_instruments` view. None timeframes = all-TFs.
        """
        instrument_set = set(instruments)
        self._instance_instruments[instance_id] = instrument_set
        if not timeframes:
            # Legacy / unfiltered â€” sentinel tuple ("*tf*") marks "all TFs".
            # Filter side checks for "*" wildcard.
            self._instance_subscriptions[instance_id] = {(inst, "*") for inst in instrument_set}
        else:
            self._instance_subscriptions[instance_id] = {
                (inst, tf) for inst in instrument_set for tf in timeframes
            }

    def build_account_handle(
        self,
        *,
        instance_id: str,
        account_id: str,
        strategy_id: str,
        account_type: str = "paper",
        initial_balance: float = 10000.0,
        gate_check=None,  # noqa: ANN001 â€” typed in BusAccountHandle
        magic: int = 0,
        risk_governor: RiskGovernor | None = None,
        broker: str = "",
        risk_pct: float | None = None,
    ) -> BusAccountHandle:
        """Construct a BusAccountHandle wired into this winglet's publish
        queue + per-instance rejection dispatch. Used by the spawn flow.
        """

        # Rejection dispatcher: deliver synchronously to the strategy via
        # the orchestrator. The strategy may not be registered yet at the
        # moment a rejection is synthesized (e.g. publish_failed before
        # the instance is fully bound), so we guard with .has().
        def _on_rejected_sync(event: RejectedSignal) -> None:
            self._dispatch_position_event_sync(instance_id, event)

        return BusAccountHandle(
            account_id=account_id,
            instance_id=instance_id,
            strategy_id=strategy_id,
            publish_signal=self._enqueue_publish,
            on_rejected_sync=_on_rejected_sync,
            gate_check=gate_check,
            # Same boot secret the executors verify with: every signal carries an
            # HMAC over the exact order (None = unverified, tests only).
            gate_secret=self.spawn_config.gate_secret if self.spawn_config else None,
            account_type=account_type,
            initial_balance=initial_balance,
            magic=magic,
            risk_governor=risk_governor,
            broker=broker,
            risk_pct=risk_pct,
        )

    # ---------- Lifecycle ----------

    async def on_start(self) -> None:
        # A fresh brain runs nothing yet, so any row still marked "running" is left
        # over from a crash or a hard stop. Clear it before anything can read it.
        self._reconcile_instance_status()
        # ** = multi-segment match. `candles.AUDUSD.M1` has 3 segments.
        await self.subscribe("candles.**")
        await self.subscribe("crisis.kill_all")
        await self.subscribe("crisis.kick_credentials")
        await self.subscribe("crisis.nuclear")
        await self.subscribe("config.update.**")
        # Phase 10.G: config-UI write paths. risk% edits persist + respawn (the
        # platform re-derives sizing cleanly â€” no live mutation of the risk path);
        # account edits update platform.db + notify the gate.
        await self.subscribe("config.set_instance_risk.**")
        await self.subscribe("config.set_account.**")
        # Phase 6c.2: lifecycle request topics (publishers: UI strategy-manager
        # tab, paper-lifecycle-manager, future CLI). Single-segment IDs use
        # `*`; multi-segment instance IDs need `**`.
        await self.subscribe("strategy.start_request.**")
        await self.subscribe("strategy.stop_request.**")
        await self.subscribe("strategy.pause_request.**")
        await self.subscribe("strategy.resume_request.**")
        # Phase 6d.5: subscribe trade events from PaperTraderWinglet (or any
        # future broker bridge that publishes on the same topics). Route
        # them back to strategy.on_position_update + keep BusAccountHandle
        # position caches in sync.
        await self.subscribe("strategy.trade_opened.**")
        await self.subscribe("strategy.trade_closed.**")
        await self.subscribe("strategy.trade_partial_closed.**")
        await self.subscribe("strategy.trade_modified.**")
        # Phase 7+ sub-7h (P10) â€” pending limit/stop order modification ack
        await self.subscribe("strategy.order_modified.**")
        await self.subscribe("strategy.trade_rejected.**")
        # Phase 7+ (P1) â€” informational news dispatch (platform handles the
        # auto-close; strategies hear about it for state-reflection)
        await self.subscribe("news.event_imminent.**")
        # Phase 7+ (sub-7d) â€” quote stream caching for 7e spread gate
        await self.subscribe("quote.**")
        # Phase 10 (#15) â€” feed each handle's cached balance from account.state so
        # the central RiskGovernor sizes off the REAL broker/paper balance (until a
        # snapshot arrives, sizing fails closed off the seed).
        await self.subscribe("account.state.**")
        if self.spawn_config is not None:
            await self.subscribe("strategy.spawn_request")
            await self.subscribe("strategy.despawn_request.**")
            # Importing a template = drop the folder in the strategies directory,
            # then ask the brain to look again (no restart).
            await self.subscribe("strategy.rescan_templates")
        self._publisher_task = asyncio.create_task(
            self._publisher_loop(), name=f"{self.name}-publisher"
        )
        self._heartbeat_publish_task = asyncio.create_task(
            self._strategy_heartbeat_loop(), name=f"{self.name}-strategy-heartbeat"
        )
        # Phase 7+ sub-7L (SEC4): start the consult-cache janitor when we
        # have a runner. Runs every cache_janitor_interval_s, calls
        # evict_expired() to delete cache.db rows past their TTL â€” closes
        # the redaction privacy boundary (full prompt/response self-destruct).
        if self._consult_runner is not None:
            self._cache_janitor_task = asyncio.create_task(
                self._cache_janitor_loop(),
                name=f"{self.name}-consult-cache-janitor",
            )

    async def on_stop(self) -> None:
        for task in (
            self._publisher_task,
            self._heartbeat_publish_task,
            self._cache_janitor_task,
        ):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._publisher_task = None
        self._heartbeat_publish_task = None
        self._cache_janitor_task = None
        # Best-effort stop of all instances
        for inst_id in list(self.orchestrator.list_instances()):
            with contextlib.suppress(Exception):
                self.orchestrator.stop_instance(inst_id)

    async def on_message(self, envelope: MessageEnvelope) -> None:
        topic = envelope.topic
        if topic.startswith("candles."):
            await self._handle_candle(envelope)
        elif topic.startswith("strategy.trade_opened."):
            self._handle_trade_opened(envelope.payload)
        elif topic.startswith("strategy.trade_closed."):
            self._handle_trade_closed(envelope.payload)
        elif topic.startswith("strategy.trade_partial_closed."):
            self._handle_trade_partial_closed(envelope.payload)
        elif topic.startswith("strategy.trade_modified."):
            self._handle_trade_modified(envelope.payload)
        elif topic.startswith("strategy.order_modified."):
            self._handle_order_modified(envelope.payload)
        elif topic.startswith("strategy.trade_rejected."):
            self._handle_trade_rejected(envelope.payload)
        elif topic.startswith("news.event_imminent."):
            self._handle_news_event_imminent(envelope.payload)
        elif topic.startswith("quote."):
            self._handle_quote(envelope.payload)
        elif topic.startswith("account.state."):
            self._handle_account_state(envelope.payload)
        elif topic.startswith("crisis."):
            self._handle_crisis(topic)
        elif topic.startswith("config.set_instance_risk."):
            await self._handle_set_instance_risk(envelope)
        elif topic.startswith("config.set_account."):
            await self._handle_set_account(envelope)
        elif topic.startswith("config.update."):
            self._handle_config_update(topic, envelope.payload)
        elif topic.startswith("strategy.start_request."):
            await self._handle_lifecycle_request("start", envelope)
        elif topic.startswith("strategy.stop_request."):
            await self._handle_lifecycle_request("stop", envelope)
        elif topic.startswith("strategy.pause_request."):
            # Pause = stop (state.json persisted). Resume restarts fresh.
            await self._handle_lifecycle_request("stop", envelope)
        elif topic.startswith("strategy.resume_request."):
            await self._handle_lifecycle_request("start", envelope)
        elif topic == "strategy.spawn_request":
            await self._handle_spawn_request(envelope.payload, envelope=envelope)
        elif topic == "strategy.rescan_templates":
            await self._handle_rescan_templates(envelope)
        elif topic.startswith("strategy.despawn_request."):
            await self._handle_despawn_request(envelope)

    # ---------- Bus â†’ orchestrator routing ----------

    async def _handle_candle(self, envelope: MessageEnvelope) -> None:
        from modules.candle_importer.models import Bar, Timeframe

        p = envelope.payload
        try:
            bar = Bar(
                symbol=p["symbol"],
                timeframe=Timeframe(p["timeframe"]),
                open_time_utc=datetime.fromisoformat(p["open_time_utc"]),
                open=p["open"],
                high=p["high"],
                low=p["low"],
                close=p["close"],
                volume=p["volume"],
                source=p.get("source", "bus"),
            )
        except (KeyError, ValueError) as e:
            _log.warning("malformed candle payload: %s", e)
            return

        # Phase 6d.5: paper fill engine moved to PaperTraderWinglet. The
        # orchestrator just dispatches candles to strategies (their on_candle
        # handlers). SL/TP detection + trade_closed publishing happens in
        # PaperTraderWinglet which subscribes the same candles topic.
        # Phase 7c (P6): per-(instrument, timeframe) filter. Subscriptions
        # holding ("*", "*") sentinel = legacy "all TFs" path.
        # Phase 9.D: record the bar's open time as the gate clock for this
        # instrument (used by the compliance gate's `when`).
        bar_open = bar.open_time_utc
        if bar_open.tzinfo is None:
            bar_open = bar_open.replace(tzinfo=UTC)
        self._latest_bar_time[bar.symbol] = bar_open

        bar_tf = bar.timeframe.value if hasattr(bar.timeframe, "value") else str(bar.timeframe)
        for inst_id in list(self.orchestrator.list_instances()):
            subs = self._instance_subscriptions.get(inst_id, set())
            if not _candle_matches_subscriptions(bar.symbol, bar_tf, subs):
                continue
            try:
                self.orchestrator.dispatch_candle(inst_id, bar)
            except Exception as e:  # noqa: BLE001
                _log.warning("dispatch_candle %s failed: %s", inst_id, e)

    def _handle_crisis(self, topic: str) -> None:
        mode = topic.split(".", 1)[1] if "." in topic else "kill_all"
        try:
            self.orchestrator.dispatch_crisis(mode)
        except Exception as e:  # noqa: BLE001
            _log.warning("dispatch_crisis %s failed: %s", mode, e)

    # ---------- Trade event handlers (Phase 6d.5) ----------

    def _handle_trade_opened(self, payload: dict) -> None:
        """strategy.trade_opened.<id> â†’ (a) drop any pending-order cache
        entry (the order has now filled), (b) update BusAccountHandle cache
        with the open position, (c) dispatch FillEvent to
        strategy.on_position_update.
        """
        instance_id = payload.get("instance_id")
        if not instance_id:
            return
        event = _fill_event_from_payload(payload)
        if event is None:
            return
        handle = self._handles.get(instance_id)
        if handle is not None:
            try:
                # Phase 7+ sub-7h: drop pending-order cache entry if this
                # ticket was previously a pending limit/stop. No-op for
                # MARKET-fill tickets (never cached as pending).
                handle._apply_pending_resolved(event.ticket_id)
                handle._apply_fill(event)
            except Exception as e:  # noqa: BLE001
                _log.warning("handle._apply_fill failed for %s: %s", instance_id, e)
        self._dispatch_position_event_sync(instance_id, event)

    def _handle_trade_closed(self, payload: dict) -> None:
        instance_id = payload.get("instance_id")
        if not instance_id:
            return
        event = _close_event_from_payload(payload)
        if event is None:
            return
        handle = self._handles.get(instance_id)
        if handle is not None:
            try:
                handle._apply_close(event)
            except Exception as e:  # noqa: BLE001
                _log.warning("handle._apply_close failed for %s: %s", instance_id, e)
        self._dispatch_position_event_sync(instance_id, event)

    def _handle_trade_partial_closed(self, payload: dict) -> None:
        """strategy.trade_partial_closed.<id> â†’ (a) reduce BusAccountHandle
        cached lots, (b) dispatch PartialCloseEvent to strategy.on_position_update.
        Ticket REMAINS open with remaining lots â€” caller must not pop it.
        """
        instance_id = payload.get("instance_id")
        if not instance_id:
            return
        event = _partial_close_event_from_payload(payload)
        if event is None:
            return
        handle = self._handles.get(instance_id)
        if handle is not None:
            try:
                handle._apply_partial_close(event.ticket_id, event.remaining_lots)
            except Exception as e:  # noqa: BLE001
                _log.warning("handle._apply_partial_close failed for %s: %s", instance_id, e)
        self._dispatch_position_event_sync(instance_id, event)

    def _handle_trade_modified(self, payload: dict) -> None:
        """strategy.trade_modified.<id> â†’ (a) update BusAccountHandle cached
        SL/TP, (b) dispatch ModifyAckEvent to strategy.on_position_update.
        """
        instance_id = payload.get("instance_id")
        if not instance_id:
            return
        event = _modify_ack_event_from_payload(payload)
        if event is None:
            return
        handle = self._handles.get(instance_id)
        if handle is not None:
            try:
                handle._apply_modify(event.ticket_id, event.new_stop_price, event.new_target_price)
            except Exception as e:  # noqa: BLE001
                _log.warning("handle._apply_modify failed for %s: %s", instance_id, e)
        self._dispatch_position_event_sync(instance_id, event)

    def _handle_order_modified(self, payload: dict) -> None:
        """strategy.order_modified.<id> â†’ (a) update BusAccountHandle pending-
        order cache, (b) dispatch OrderModifyAckEvent to on_position_update.

        Phase 7+ sub-7h (P10). Distinct from `_handle_trade_modified` which
        handles OPEN-position modifications; this handler routes PENDING-order
        modifications (limit_price, stop_trigger_price, etc).
        """
        instance_id = payload.get("instance_id")
        if not instance_id:
            return
        event = _order_modify_ack_event_from_payload(payload)
        if event is None:
            return
        handle = self._handles.get(instance_id)
        if handle is not None:
            try:
                handle._apply_order_modify(event)
            except Exception as e:  # noqa: BLE001
                _log.warning("handle._apply_order_modify failed for %s: %s", instance_id, e)
        self._dispatch_position_event_sync(instance_id, event)

    def _handle_quote(self, payload: dict) -> None:
        """quote.<instrument> â†’ fan out to every BusAccountHandle cache.

        Phase 7+ (sub-7d). Every handle gets every instrument's quote â€” small
        memory footprint (~5 instruments Ã— 1KB payload = 5KB per handle).
        Handles use this in 7e for pre-publish spread gate checks.
        """
        if not payload:
            return
        for handle in self._handles.values():
            try:
                handle._apply_quote(payload)
            except Exception as e:  # noqa: BLE001 â€” observability
                _log.warning("handle._apply_quote failed: %s", e)

    def _handle_account_state(self, payload: dict) -> None:
        """account.state.<id> â†’ update the cached balance on every handle for that
        account, so the RiskGovernor sizes off the REAL broker/paper balance.

        Phase 10 (#15). Payload = asdict(AccountSnapshot). We only need the financial
        fields for AccountInfo; DD/peaks are the gate's concern.
        """
        account_id = payload.get("account_id")
        if not account_id:
            return
        ts_raw = payload.get("ts_utc")
        try:
            snapshot_time = (
                datetime.fromisoformat(ts_raw) if isinstance(ts_raw, str) else datetime.now(tz=UTC)
            )
        except ValueError:
            snapshot_time = datetime.now(tz=UTC)
        info = AccountInfo(
            account_id=account_id,
            balance=float(payload.get("balance", 0.0)),
            equity=float(payload.get("equity", 0.0)),
            margin=float(payload.get("margin", 0.0)),
            free_margin=float(payload.get("free_margin", 0.0)),
            margin_level_pct=float(payload.get("margin_level_pct", 0.0)),
            floating_pnl_usd=float(payload.get("floating_pnl_usd", 0.0)),
            open_positions_count=len(payload.get("open_positions", []) or []),
            snapshot_time=snapshot_time,
        )
        for handle in self._handles.values():
            if handle.account_id != account_id:
                continue
            try:
                handle._apply_account_snapshot(info)
            except Exception as e:  # noqa: BLE001 â€” observability
                _log.warning("handle._apply_account_snapshot failed: %s", e)

    def _handle_news_event_imminent(self, payload: dict) -> None:
        """news.event_imminent.<event_id> â†’ dispatch NewsEvent(informational)
        to every instance that trades an instrument matching the affected
        currencies (substring match â€” USD news affects AUDUSD, USDJPY,
        XAUUSD; not EURGBP). Platform's paper-trader/broker has already
        force-closed positions; this is for strategy state-reflection.

        Uses `orchestrator.dispatch_news` for consistency with other event
        dispatchers (dispatch_candle, dispatch_crisis) â€” error handling +
        instance-existence check live in `_safe_call` inside orchestrator.
        Each dispatched instance also gets a `logs.audit` event written
        for compliance trail (FTMO audit chain).
        """
        currencies = payload.get("currencies") or []
        if not currencies:
            return
        currency_set = {str(c).upper() for c in currencies if c}
        event = _news_event_from_payload(payload)
        if event is None:
            return

        for inst_id in list(self.orchestrator.list_instances()):
            subs = self._instance_subscriptions.get(inst_id, set())
            # Check if any subscribed instrument matches an affected currency
            affected = any(any(c in inst.upper() for c in currency_set) for inst, _tf in subs)
            if not affected:
                continue
            if not self.orchestrator.has(inst_id):
                continue
            # Use orchestrator.dispatch_news for consistency with
            # dispatch_candle / dispatch_crisis â€” _safe_call handles errors.
            self.orchestrator.dispatch_news(inst_id, event)
            # Per-instance audit row via logs.audit (FTMO compliance trail)
            self._enqueue_publish(
                "logs.audit",
                {
                    "action_category": "system",
                    "action_type": "NEWS_DISPATCHED_TO_STRATEGY",
                    "severity": "info",
                    "actor": "orchestrator",
                    "target": inst_id,
                    "context_json": {
                        "event_id": event.event_id,
                        "event_name": event.event_name,
                        "currencies": list(event.currencies),
                        "scheduled_at": event.scheduled_at.isoformat(),
                    },
                },
            )

    def _handle_trade_rejected(self, payload: dict) -> None:
        instance_id = payload.get("instance_id")
        if not instance_id:
            return
        event = RejectedSignal(
            ticket_id=int(payload.get("ticket_id", 0)),
            instrument=str(payload.get("instrument", "")),
            reason=str(payload.get("reason", "unknown")),
            detail=str(payload.get("detail", "")),
        )
        handle = self._handles.get(instance_id)
        if handle is not None:
            # Phase 7+ sub-7h: drop pending-order cache entry on rejection
            # (e.g. cancel_order ack, news_cancelled sweep, order_expired).
            # No-op for tickets that were never pending.
            try:
                handle._apply_pending_resolved(event.ticket_id)
            except Exception as e:  # noqa: BLE001
                _log.warning("handle._apply_pending_resolved failed for %s: %s", instance_id, e)
        self._dispatch_position_event_sync(instance_id, event)

    def _dispatch_position_event_sync(
        self,
        instance_id: str,
        event: (
            FillEvent
            | CloseEvent
            | PartialCloseEvent
            | ModifyAckEvent
            | OrderModifyAckEvent
            | RejectedSignal
        ),
    ) -> None:
        """Best-effort sync dispatch of an event to strategy.on_position_update.
        Used by both bus-event handlers and the synchronous gate-rejection path
        inside BusAccountHandle.
        """
        if not self.orchestrator.has(instance_id):
            # Strategy not yet registered (e.g. early-arriving event from
            # state recovery, or rejection raised before register_instance
            # completed). Silently drop â€” re-dispatch will happen on next
            # republish or be irrelevant.
            return
        live = self.orchestrator.get(instance_id)
        try:
            live.strategy.on_position_update(event)
        except Exception as e:  # noqa: BLE001 â€” observability
            _log.warning("strategy.on_position_update raised for %s: %s", instance_id, e)

    async def _handle_spawn_request(
        self, payload: dict, *, envelope: MessageEnvelope | None = None
    ) -> None:
        """Topic: strategy.spawn_request â€” payload {strategy_id, account_id,
        run_tag, optional auto_start}.

        Replies on `strategy.spawn_request.response` with the instance id (or the
        reason it failed) and still publishes `strategy.spawn_completed.<id>` /
        `strategy.spawn_failed.<cid>` for observers. `envelope=None` means an
        internal caller (config reload) â€” no bus reply then.
        """
        if self.spawn_config is None:
            _log.warning("spawn_request received but SpawnConfig is None")
            await self.reply_command(
                envelope,
                ok=False,
                code=ERR_BAD_REQUEST,
                message=(
                    "strategy spawning is disabled on this brain: no templates are "
                    "loaded (desk_run runs with template_dirs={}). Start the "
                    "operator brain or register templates first."
                ),
            )
            return
        cfg = self.spawn_config
        correlation_id = str(payload.get("correlation_id") or uuid.uuid4().hex[:12])
        strategy_id = payload.get("strategy_id")
        account_id = payload.get("account_id")
        run_tag = payload.get("run_tag")
        auto_start = bool(payload.get("auto_start", True))
        # 10.G: reload an existing instance in place (regenerate config.json from
        # edited overrides, keep folder/magic/state) instead of erroring on the folder.
        allow_existing = bool(payload.get("allow_existing", False))
        if not (strategy_id and account_id and run_tag):
            message = "missing required field: strategy_id|account_id|run_tag"
            await self._publish_spawn_failure(correlation_id, message)
            await self.reply_command(envelope, ok=False, code=ERR_BAD_REQUEST, message=message)
            return

        template_path = cfg.template_dirs.get(strategy_id)
        if template_path is None:
            message = f"unknown strategy_id {strategy_id!r}"
            await self._publish_spawn_failure(correlation_id, message)
            await self.reply_command(
                envelope,
                ok=False,
                code=ERR_NOT_FOUND,
                message=message,
                detail={"known_strategy_ids": sorted(cfg.template_dirs)},
            )
            return

        # Fail with an actionable message before touching the filesystem/DB: a
        # missing account otherwise surfaces as a raw FOREIGN KEY IntegrityError.
        if cfg.platform_engine is not None and self._account_row(account_id) is None:
            known_accounts = self._account_ids()
            message = (
                f"unknown account {account_id!r} â€” create it in the cockpit "
                f"(Management â†’ Credentials) or use one of "
                f"{known_accounts or ['paper_1 (seeded on first run)']}"
            )
            await self._publish_spawn_failure(correlation_id, message)
            await self.reply_command(
                envelope,
                ok=False,
                code=ERR_NOT_FOUND,
                message=message,
                detail={"known_account_ids": known_accounts},
            )
            return

        try:
            loaded = cfg.template_loader.load(template_path)
            from .instance_spawner import (  # local to keep import light
                compute_instance_id,
                spawn_instance,
                write_overrides,
            )

            # Bucket-B config overrides attached at spawn (UI spawn-form / manifest): persist
            # them to platform.db FIRST, keyed by the instance_id, so spawn_instance bakes them
            # into the instance's config.json (same write_overrides path 10.G's risk-edit uses).
            overrides = payload.get("overrides")
            if overrides:
                _iid = compute_instance_id(
                    loaded.module_json.name, loaded.module_json.magic_base, account_id, run_tag
                )
                write_overrides(cfg.platform_engine, _iid, dict(overrides))

            spawned = await asyncio.to_thread(
                spawn_instance,
                loaded_template=loaded,
                instance_root=cfg.instance_root,
                account_id=account_id,
                run_tag=run_tag,
                engine=cfg.platform_engine,
                allow_existing=allow_existing,
            )

            # Load strategy class from spawned instance folder
            unique = f"_orchwg_{spawned.instance_id.replace('.', '_')}_{uuid.uuid4().hex[:6]}"
            spec = importlib.util.spec_from_file_location(
                unique, spawned.instance_path / "strategy.py"
            )
            if spec is None or spec.loader is None:
                raise RuntimeError(f"Cannot load strategy.py for {spawned.instance_id}")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[unique] = mod
            await asyncio.to_thread(spec.loader.exec_module, mod)
            # Find StrategyBase subclass (loader validated this earlier so just pick
            # the registered one with matching name attribute)
            strategy_cls = None
            from .strategy_base import StrategyBase as _SB

            for attr in vars(mod).values():
                if isinstance(attr, type) and issubclass(attr, _SB) and attr is not _SB:
                    strategy_cls = attr
                    break
            if strategy_cls is None:
                raise RuntimeError(f"No StrategyBase subclass in {spawned.instance_path}")

            strategy = strategy_cls(instance_path=spawned.instance_path)

            # Phase 7+ (P5): inject Claude consult runner if any consult is
            # enabled in this template's default_config.json. Strategies
            # without consults declared (V17, dummy fixture) just keep the
            # init-time None and fall through to fallback_disabled.
            self._inject_consult_runner(
                strategy=strategy,
                strategy_id=strategy_id,
                instance_id=spawned.instance_id,
                loaded=loaded,
            )

            # Phase 7+ sub-7L (audit fix SEC1): build the FTMO compliance
            # gate closure if the orchestrator has a PropDemoManager. This
            # gate enforces weekend close + daily DD + news restriction +
            # crisis lock on every place_order. Without it, FTMO compliance
            # is effectively disabled for spawned strategies â€” see
            # PHASE7_AUDIT_FINDINGS.md SEC1.
            gate_check = self._build_compliance_gate_check(account_id)

            # Phase 9.E step 3: route on the REAL account_type from platform.db
            # (was hardcoded "paper"). The strategy still runs in-process with a
            # BusAccountHandle regardless of type â€” only the FILL ENGINE differs,
            # and it self-selects off the bus: PaperTraderWinglet handles paper,
            # BrokerBridgeWinglet handles demo/live (it arms instances for its own
            # account from the spawn_completed event). So routing = stamping the
            # handle + the spawn_completed event with the true account_type.
            account_type = self._lookup_account_type(account_id)
            # Phase 10 (#15): when a RiskGovernor is configured, the platform sizes
            # this instance's orders centrally from risk% (gatekeeper). Resolve the
            # broker (for specs) + the effective risk% (config, capped) at spawn.
            risk_governor = self.spawn_config.risk_governor if self.spawn_config else None
            broker = self._lookup_broker(account_id) if risk_governor is not None else ""
            risk_pct = (
                self._resolve_risk_pct(spawned.instance_path) if risk_governor is not None else None
            )
            handle = self.build_account_handle(
                instance_id=spawned.instance_id,
                account_id=account_id,
                strategy_id=strategy_id,
                account_type=account_type,
                initial_balance=cfg.initial_balance,
                gate_check=gate_check,
                magic=spawned.magic,  # Phase 9.B/D2: stamp signals with the instance magic
                risk_governor=risk_governor,
                broker=broker,
                risk_pct=risk_pct,
            )

            # Register (optionally start) â€” register_instance calls start_instance
            instruments = list(loaded.module_json.instruments)
            timeframes = list(loaded.module_json.timeframes)
            if auto_start:
                self.register_instance(
                    instance_id=spawned.instance_id,
                    strategy=strategy,
                    account_handle=handle,
                    state_path=spawned.instance_path / "state.json",
                    instruments=instruments,
                    timeframes=timeframes,
                )
            else:
                self._handles[spawned.instance_id] = handle
                self._set_subscriptions(spawned.instance_id, instruments, timeframes)

            self._enqueue_publish(
                f"strategy.spawn_completed.{spawned.instance_id}",
                {
                    "correlation_id": correlation_id,
                    "instance_id": spawned.instance_id,
                    "strategy_id": strategy_id,
                    "account_id": account_id,
                    "run_tag": run_tag,
                    # Phase 9 (D2): the unique per-instance broker magic, so
                    # downstream fill engines tag this instance's orders without
                    # a separate DB lookup (DB row is the fallback / source of truth).
                    "magic": spawned.magic,
                    # Phase 9.E step 3: the real account_type â€” the fill engines
                    # self-select on this (paper-trader handles "paper";
                    # broker-bridge arms only "demo"/"live" on its own account).
                    "account_type": account_type,
                    "auto_started": auto_start,
                },
            )
            await self.reply_command(
                envelope,
                ok=True,
                result={
                    "instance_id": spawned.instance_id,
                    "strategy_id": strategy_id,
                    "account_id": account_id,
                    "run_tag": run_tag,
                    "account_type": account_type,
                    "auto_started": auto_start,
                },
            )
            if envelope is not None:
                await self.audit_command(
                    envelope,
                    "STRATEGY_SPAWNED",
                    target=spawned.instance_id,
                    context={"strategy_id": strategy_id, "account_id": account_id},
                )
        except Exception as e:  # noqa: BLE001
            _log.warning("spawn_request failed for %s: %s", strategy_id, e)
            await self._publish_spawn_failure(correlation_id, str(e))
            await self.reply_command(envelope, ok=False, code=ERR_INTERNAL, message=str(e))

    async def _publish_spawn_failure(self, correlation_id: str, reason: str) -> None:
        self._enqueue_publish(
            f"strategy.spawn_failed.{correlation_id}",
            {"correlation_id": correlation_id, "reason": reason},
        )

    async def _handle_lifecycle_request(self, action: str, envelope: MessageEnvelope) -> None:
        """Topic: strategy.<action>_request.<instance_id>

        `start` = re-start an instance that was previously registered + stopped.
        `stop`  = graceful stop + state persist (used for both stop & pause).

        Always replies (canonical contract), including for no-ops: a caller can
        distinguish "applied" from "already running" / "unknown instance".
        """
        topic = envelope.topic
        prefix_len = len(f"strategy.{action}_request.")
        # But action may have been mapped from pauseâ†’stop or resumeâ†’start;
        # split off `strategy.<verb>_request.` based on actual topic prefix.
        verb = action
        for verb_prefix in (
            "strategy.start_request.",
            "strategy.stop_request.",
            "strategy.pause_request.",
            "strategy.resume_request.",
        ):
            if topic.startswith(verb_prefix):
                prefix_len = len(verb_prefix)
                # Report the verb the caller asked for: a pause that answers
                # `action: "stop"` reads like a misrouted command.
                verb = verb_prefix.removeprefix("strategy.").removesuffix("_request.")
                break
        instance_id = topic[prefix_len:]
        if not instance_id:
            _log.warning("lifecycle request with empty instance_id: %s", topic)
            await self.reply_command(
                envelope,
                ok=False,
                code=ERR_BAD_REQUEST,
                message="lifecycle request without an instance_id",
            )
            return
        try:
            if action == "start":
                if self.orchestrator.has(instance_id):
                    _log.info("Instance %s already running; start is a no-op", instance_id)
                    await self.reply_command(
                        envelope,
                        ok=True,
                        result={
                            "instance_id": instance_id,
                            "action": "start",
                            "applied": False,
                            "reason": "already_running",
                        },
                    )
                    return
                # A stopped/paused instance still exists (folder + platform.db row);
                # restart it in place so pauseâ†’resume is not a dead end. Reuses the
                # same reload path as the 10.G risk edit (keep folder/magic/state).
                outcome = await self._restart_registered_instance(instance_id)
                if outcome == "unknown":
                    await self.reply_command(
                        envelope,
                        ok=False,
                        code=ERR_NOT_FOUND,
                        message=(
                            f"instance {instance_id!r} is not registered â€” spawn it first "
                            "(Strategy Manager -> Spawn)"
                        ),
                    )
                    return
                if outcome == "failed":
                    await self.reply_command(
                        envelope,
                        ok=False,
                        code=ERR_INTERNAL,
                        message=(
                            f"instance {instance_id!r} exists but could not be started â€” "
                            "see the brain log for the reason"
                        ),
                    )
                    return
                await self.reply_command(
                    envelope,
                    ok=True,
                    result={"instance_id": instance_id, "action": verb, "applied": True},
                )
                await self.audit_command(envelope, f"STRATEGY_{action.upper()}", target=instance_id)
                return

            if not self.orchestrator.has(instance_id):
                _log.info("stop_request for instance %s that is not running", instance_id)
                await self.reply_command(
                    envelope,
                    ok=True,
                    result={
                        "instance_id": instance_id,
                        "action": verb,
                        "applied": False,
                        "reason": "not_running",
                    },
                )
                return
            self.orchestrator.stop_instance(instance_id)
            self._set_instance_status(instance_id, "stopped")
            await self.reply_command(
                envelope,
                ok=True,
                result={"instance_id": instance_id, "action": verb, "applied": True},
            )
            await self.audit_command(envelope, f"STRATEGY_{action.upper()}", target=instance_id)
        except Exception as e:  # noqa: BLE001
            _log.warning("lifecycle %s for %s failed: %s", action, instance_id, e)
            await self.reply_command(envelope, ok=False, code=ERR_INTERNAL, message=str(e))

    async def _restart_registered_instance(self, instance_id: str) -> str:
        """Start a stopped instance back up. Returns "started" | "unknown" | "failed".

        "unknown" = no such instance anywhere (never spawned, or despawned);
        "failed" = the row exists but the in-place respawn did not register it, which
        is the dangerous case the caller must report instead of faking success.
        """
        if self.spawn_config is None or self.spawn_config.platform_engine is None:
            return "unknown"
        from sqlalchemy.orm import Session

        from db.models import Instance

        with Session(self.spawn_config.platform_engine) as session:
            inst = session.get(Instance, instance_id)
            if inst is None:
                return "unknown"
            strategy_id, account_id, run_tag = inst.strategy_id, inst.account_id, inst.run_tag
        _log.info(
            "restart_request: respawning stopped instance %s (%s/%s/%s)",
            instance_id,
            strategy_id,
            account_id,
            run_tag,
        )
        await self._handle_spawn_request(
            {
                "strategy_id": strategy_id,
                "account_id": account_id,
                "run_tag": run_tag,
                "auto_start": True,
                "allow_existing": True,
            }
        )
        return "started" if self.orchestrator.has(instance_id) else "failed"

    async def _handle_rescan_templates(self, envelope: MessageEnvelope) -> None:
        """Topic: strategy.rescan_templates.

        Importing a strategy = dropping its folder in the strategies directory. This
        re-reads that directory, re-registers what loads, and swaps the in-memory
        spawn catalogue â€” so a new template is spawnable without restarting the brain.
        Also answers with the rejected folders, because a template that silently does
        not appear is the worst possible outcome.
        """
        cfg = self.spawn_config
        if cfg is None or cfg.platform_engine is None:
            await self.reply_command(
                envelope,
                ok=False,
                code=ERR_DENIED,
                message="template rescan is disabled: this brain has no SpawnConfig",
            )
            return
        from db.engines import display_path

        from .bundled import scan_templates
        from .loader import TemplateLoader

        root = _rescan_root(cfg)
        try:
            scan = await asyncio.to_thread(scan_templates, root)
            loaded = {sid: template.template_path for sid, template in scan.loaded.items()}
            for template in scan.loaded.values():
                TemplateLoader.register(template, cfg.platform_engine, status="ready")
        except Exception as e:  # noqa: BLE001 â€” report, never crash the lifecycles
            _log.warning("template rescan failed: %s", e)
            await self.reply_command(envelope, ok=False, code=ERR_INTERNAL, message=str(e))
            return

        added = sorted(set(loaded) - set(cfg.template_dirs))
        removed = sorted(set(cfg.template_dirs) - set(loaded))
        # Swapping in place keeps every other holder of this dict (spawn handler,
        # earlier references) looking at the same object.
        cfg.template_dirs.clear()
        cfg.template_dirs.update(loaded)
        _log.info(
            "template rescan: %d loaded (%d new, %d gone), %d rejected",
            len(loaded),
            len(added),
            len(removed),
            len(scan.problems),
        )
        await self.reply_command(
            envelope,
            ok=True,
            result={
                "root": str(root),
                "root_display": display_path(root),
                "loaded": sorted(loaded),
                "added": added,
                "removed": removed,
                "problems": [{"folder": p.folder, "reason": p.reason} for p in scan.problems],
            },
        )
        await self.audit_command(
            envelope,
            "STRATEGY_TEMPLATES_RESCANNED",
            target=str(root),
            context={"loaded": len(loaded), "added": added, "removed": removed},
        )

    async def _handle_despawn_request(self, envelope: MessageEnvelope) -> None:
        """Topic: strategy.despawn_request.<instance_id>.

        Stop the instance, then delete its folder + `platform.db` rows. This is the
        operator's "remove" action: destructive but reproducible (respawn recreates
        it), so the reply reports exactly what was removed.
        """
        instance_id = envelope.topic[len("strategy.despawn_request.") :]
        from .instance_spawner import _SAFE_INSTANCE_ID, InstanceSpawnError, despawn_instance

        if not instance_id:
            await self.reply_command(
                envelope,
                ok=False,
                code=ERR_BAD_REQUEST,
                message="despawn request without an instance_id",
            )
            return
        # The id is a directory name: reject traversal/absolute paths before any
        # filesystem call (audit C5).
        if not _SAFE_INSTANCE_ID.fullmatch(instance_id):
            await self.reply_command(
                envelope,
                ok=False,
                code=ERR_BAD_REQUEST,
                message=f"invalid instance_id {instance_id!r}",
            )
            return
        if self.spawn_config is None:
            await self.reply_command(
                envelope,
                ok=False,
                code=ERR_DENIED,
                message="despawn is not enabled: this brain was started without SpawnConfig",
            )
            return
        cfg = self.spawn_config

        try:
            was_running = self.orchestrator.has(instance_id)
            if was_running:
                self.orchestrator.stop_instance(instance_id)
            removed = await asyncio.to_thread(
                despawn_instance,
                instance_id=instance_id,
                instance_root=cfg.instance_root,
                engine=cfg.platform_engine,
            )
        except InstanceSpawnError as e:
            _log.warning("despawn of %s failed: %s", instance_id, e)
            await self.reply_command(envelope, ok=False, code=ERR_INTERNAL, message=str(e))
            return
        await self.reply_command(
            envelope,
            ok=True,
            result={
                "instance_id": instance_id,
                "action": "despawn",
                "was_running": was_running,
                "removed": removed,
            },
        )
        await self.audit_command(
            envelope,
            "STRATEGY_DESPAWN",
            severity="warning",
            target=instance_id,
            context={"was_running": was_running, "removed": removed},
        )

    async def _handle_set_instance_risk(self, envelope: MessageEnvelope) -> None:
        """Topic: config.set_instance_risk.<instance_id> (Phase 10.G).

        Persist a new risk_per_trade_pct override (DB = source of truth) then
        RESPAWN the instance so the platform re-derives its sizing risk% from a
        fresh config.json â€” we deliberately do NOT live-mutate the running risk
        path (gatekeeper doctrine: that path stays frozen).
        """
        topic = envelope.topic
        payload = envelope.payload
        if self.spawn_config is None:
            _log.warning("set_instance_risk received but SpawnConfig is None")
            await self.reply_command(
                envelope,
                ok=False,
                code=ERR_BAD_REQUEST,
                message="config editing is disabled on this brain (no SpawnConfig)",
            )
            return
        instance_id = topic[len("config.set_instance_risk.") :]
        try:
            risk = float(payload["risk_per_trade_pct"])
        except (KeyError, TypeError, ValueError):
            _log.warning("set_instance_risk %s: missing/invalid risk_per_trade_pct", instance_id)
            await self.reply_command(
                envelope,
                ok=False,
                code=ERR_BAD_REQUEST,
                message="risk_per_trade_pct is required and must be a number",
            )
            return
        if not (0.0 < risk <= 100.0):
            _log.warning("set_instance_risk %s: risk %.4f out of range (0,100]", instance_id, risk)
            await self.reply_command(
                envelope,
                ok=False,
                code=ERR_BAD_REQUEST,
                message=f"risk_per_trade_pct must be in (0, 100], got {risk}",
            )
            return

        from sqlalchemy.orm import Session

        from db.models import Instance

        from .instance_spawner import write_overrides

        with Session(self.spawn_config.platform_engine) as session:
            inst = session.get(Instance, instance_id)
            if inst is None:
                _log.warning("set_instance_risk: unknown instance %s", instance_id)
                await self.reply_command(
                    envelope,
                    ok=False,
                    code=ERR_NOT_FOUND,
                    message=f"unknown instance {instance_id!r}",
                )
                return
            strategy_id, account_id, run_tag = inst.strategy_id, inst.account_id, inst.run_tag

        write_overrides(
            self.spawn_config.platform_engine, instance_id, {"risk_per_trade_pct": risk}
        )
        # In-place reload: stop (unregister, persist state) then re-spawn with
        # allow_existing â€” keeps folder/magic/state, regenerates config.json from
        # the new override, rebuilds the handle so sizing re-derives the risk%.
        # We do NOT live-mutate the running risk path (gatekeeper doctrine).
        was_running = self.orchestrator.has(instance_id)
        if was_running:
            with contextlib.suppress(Exception):
                self.orchestrator.stop_instance(instance_id)
        await self._handle_spawn_request(
            {
                "strategy_id": strategy_id,
                "account_id": account_id,
                "run_tag": run_tag,
                "auto_start": was_running,
                "allow_existing": True,
            }
        )
        # FIX#6: if it was running but the reload left it un-registered, the instance
        # went DARK on a config edit â€” that's trade-relevant, so ALERT (not just a log).
        if was_running and not self.orchestrator.has(instance_id):
            self._enqueue_publish(
                "notify.send",
                {
                    "severity": "critical",
                    "title": f"Instance went dark on risk edit ({instance_id})",
                    "body": "risk% override persisted but the in-place reload did not "
                    "re-register the instance â€” it is STOPPED. Re-spawn it.",
                    "source": "config-reload",
                },
            )
            _log.error("set_instance_risk %s: reload left instance unregistered", instance_id)
            await self.reply_command(
                envelope,
                ok=False,
                code=ERR_INTERNAL,
                message=(
                    "risk override persisted, but the in-place reload left the "
                    "instance stopped â€” re-spawn it from the Strategy Manager"
                ),
            )
            return
        _log.info("set_instance_risk %s -> %.4f%% (persisted + in-place reload)", instance_id, risk)
        await self.reply_command(
            envelope,
            ok=True,
            result={
                "instance_id": instance_id,
                "risk_per_trade_pct": risk,
                "was_running": was_running,
            },
        )
        await self.audit_command(
            envelope,
            "CONFIG_SET_INSTANCE_RISK",
            target=instance_id,
            context={"risk_per_trade_pct": risk, "was_running": was_running},
        )

    async def _handle_set_account(self, envelope: MessageEnvelope) -> None:
        """Topic: config.set_account.<account_id> (Phase 10.G).

        Update editable per-account config in platform.db (initial_balance_usd
        = the static total-DD anchor; daily_dd_budget_pct = display/cockpit
        budget). Publishes account.config.updated.<id> so the live gate refreshes
        its anchor map without a brain restart.
        """
        topic = envelope.topic
        payload = envelope.payload
        if self.spawn_config is None:
            await self.reply_command(
                envelope,
                ok=False,
                code=ERR_BAD_REQUEST,
                message="config editing is disabled on this brain (no SpawnConfig)",
            )
            return
        account_id = topic[len("config.set_account.") :]

        from sqlalchemy.orm import Session

        from db.models import Account

        updated: dict = {}
        with Session(self.spawn_config.platform_engine) as session:
            acct = session.get(Account, account_id)
            if acct is None:
                _log.warning("set_account: unknown account %s", account_id)
                await self.reply_command(
                    envelope,
                    ok=False,
                    code=ERR_NOT_FOUND,
                    message=f"unknown account {account_id!r}",
                )
                return
            if "initial_balance_usd" in payload and payload["initial_balance_usd"] is not None:
                try:
                    val = float(payload["initial_balance_usd"])
                    if val > 0:
                        acct.initial_balance_usd = val
                        updated["initial_balance_usd"] = val
                except (TypeError, ValueError):
                    _log.warning("set_account %s: invalid initial_balance_usd", account_id)
            if "daily_dd_budget_pct" in payload and payload["daily_dd_budget_pct"] is not None:
                try:
                    val = float(payload["daily_dd_budget_pct"])
                    if 0.0 < val <= 100.0:
                        acct.daily_dd_budget_pct = val
                        updated["daily_dd_budget_pct"] = val
                except (TypeError, ValueError):
                    _log.warning("set_account %s: invalid daily_dd_budget_pct", account_id)
            if updated:
                session.commit()
        if updated:
            with contextlib.suppress(Exception):
                await self.publish(
                    f"account.config.updated.{account_id}", {"account_id": account_id, **updated}
                )
            _log.info("set_account %s updated: %s", account_id, updated)
            await self.reply_command(
                envelope,
                ok=True,
                result={"account_id": account_id, "updated": updated},
            )
            await self.audit_command(
                envelope, "CONFIG_SET_ACCOUNT", target=account_id, context={"updated": updated}
            )
            return
        await self.reply_command(
            envelope,
            ok=False,
            code=ERR_BAD_REQUEST,
            message="no valid fields to update (initial_balance_usd / daily_dd_budget_pct)",
        )

    def _handle_config_update(self, topic: str, payload: dict) -> None:
        # Topic: config.update.<instance_id>
        instance_id = topic[len("config.update.") :]
        try:
            self.orchestrator.dispatch_config_update(instance_id, dict(payload))
        except Exception as e:  # noqa: BLE001
            _log.warning("config.update %s failed: %s", instance_id, e)

    # ---------- Claude consult injection (Phase 7+ P5) ----------

    def _account_row(self, account_id: str) -> object | None:
        """The Account row, or None when unknown (fail-soft on DB errors)."""
        cfg = self.spawn_config
        if cfg is None or cfg.platform_engine is None:
            return None
        try:
            from sqlalchemy.orm import Session

            from db.models import Account

            with Session(cfg.platform_engine) as session:
                return session.get(Account, account_id)
        except Exception as exc:  # noqa: BLE001 â€” never block a spawn on this lookup
            _log.warning("account lookup failed for %s: %s", account_id, exc)
            return None

    def _account_ids(self) -> list[str]:
        cfg = self.spawn_config
        if cfg is None or cfg.platform_engine is None:
            return []
        try:
            from sqlalchemy import select
            from sqlalchemy.orm import Session

            from db.models import Account

            with Session(cfg.platform_engine) as session:
                return sorted(session.scalars(select(Account.account_id)).all())
        except Exception as exc:  # noqa: BLE001
            _log.warning("account list failed: %s", exc)
            return []

    def _lookup_account_type(self, account_id: str) -> str:
        """Phase 9.E step 3: read the account's type from platform.db so the
        spawn flow routes paper vs demo/live correctly (was hardcoded "paper").

        Falls back to "paper" if the row/engine is absent â€” the safest default
        (paper never touches a broker), and keeps unit-test flows that pass no
        platform_engine working unchanged.
        """
        cfg = self.spawn_config
        if cfg is None or cfg.platform_engine is None:
            return "paper"
        try:
            from sqlalchemy.orm import Session

            from db.models import Account

            with Session(cfg.platform_engine) as session:
                acc = session.get(Account, account_id)
            return acc.account_type if acc is not None else "paper"
        except Exception as e:  # noqa: BLE001 â€” observability; default safe
            _log.warning(
                "account_type lookup failed for %s: %s â€” defaulting paper", account_id, e
            )
            return "paper"

    def _lookup_broker(self, account_id: str) -> str:
        """Broker key for an account from platform.db (for the RiskGovernor's specs)."""
        cfg = self.spawn_config
        if cfg is None or cfg.platform_engine is None:
            return ""
        try:
            from sqlalchemy.orm import Session

            from db.models import Account

            with Session(cfg.platform_engine) as session:
                acc = session.get(Account, account_id)
            return acc.broker if acc is not None else ""
        except Exception as e:  # noqa: BLE001
            _log.warning("broker lookup failed for %s: %s", account_id, e)
            return ""

    def _resolve_risk_pct(self, instance_path: Path) -> float | None:
        """Effective risk% for central sizing: the instance config.json's
        bucket_b_overrideable.risk_per_trade_pct (= template default with any baked
        instance override), clamped to the account cap. The per-account cap field is
        a later sub-step â†’ for now the platform default (1%) is the cap.
        """
        instance_pct = None
        cfg_file = instance_path / "config.json"
        if cfg_file.is_file():
            try:
                data = json.loads(cfg_file.read_text(encoding="utf-8"))
                instance_pct = data.get("bucket_b_overrideable", {}).get("risk_per_trade_pct")
            except Exception as e:  # noqa: BLE001
                # FIX#1: never SWALLOW a risk-config read error â€” a corrupt config
                # silently sizing at the platform default is a fail-open on the risk
                # path. Surface it loudly; resolve_risk_pct still applies the
                # conservative platform default, but the failure is now auditable.
                _log.warning(
                    "RISK CONFIG unreadable for %s (%s) â€” sizing falls back to the "
                    "platform default risk%%; investigate the instance config.json",
                    instance_path,
                    e,
                )
        return resolve_risk_pct(
            account_pct=None,
            template_pct=None,
            instance_pct=float(instance_pct) if instance_pct is not None else None,
        )

    def _gate_clock(self, instrument: str) -> datetime:
        """Phase 9.D: the timestamp the compliance gate evaluates `when` against.

        Latest bar open time for `instrument` if one has been seen (replay â†’
        historical; live â†’ â‰ˆnow as bars close), else wall-clock UTC (no bar yet).
        """
        bar_time = self._latest_bar_time.get(instrument)
        return bar_time if bar_time is not None else datetime.now(tz=UTC)

    def _build_compliance_gate_check(self, account_id: str):  # noqa: ANN202
        """Build a `gate_check` closure that BusAccountHandle calls before
        publishing each signal. Adapts OrderRequest â†’ TradeActionRequest +
        PropDemoManager.is_action_allowed â†’ GateDecision.

        Phase 7+ sub-7L (audit fix SEC1). Returns None when SpawnConfig has
        no PropDemoManager â€” that branch is acceptable for unit-test flow
        only; production deployments MUST configure a PropDemoManager.

        Phase 9.D: the `when` field reads the latest bar time for the order's
        instrument (`_gate_clock`) so weekend/news/staleness checks use BAR time
        under replay and â‰ˆwall-clock live (bar time tracks real time as bars
        close). Falls back to wall-clock before any bar for that instrument.
        """
        cfg = self.spawn_config
        if cfg is None or cfg.prop_demo_manager is None:
            return None

        # Local import keeps the strategy_harness package independent of
        # prop_demo_manager at module load time (test fixtures may not
        # configure it).
        from modules.prop_demo_manager.manager import (
            ActionType,
            TradeActionRequest,
        )

        from .bus_account_handle import GateDecision

        manager = cfg.prop_demo_manager

        def _gate(order):  # noqa: ANN001 â€” typed via Protocol at call site
            req = TradeActionRequest(
                action=ActionType.OPEN_TRADE,
                account_id=account_id,
                instrument=order.instrument,
                when=self._gate_clock(order.instrument),
                direction=(
                    order.direction.value if hasattr(order.direction, "value") else order.direction
                ),
                lots=order.lots,
            )
            decision = manager.is_action_allowed(req)
            if not decision.allowed:
                return GateDecision(
                    allowed=decision.allowed,
                    reason=decision.reason,
                    detail=decision.detail,
                )
            # Phase 10 (#12): portfolio open-risk HARD gate â€” refuse if existing open
            # risk on the account + this candidate would exceed the budget. Lives here
            # (not in the per-account PropDemoManager) because it needs cross-instance
            # open-risk (journals) + the candidate's sized risk (governor).
            breach = self._open_risk_breach(account_id, order, manager.rules)
            if breach is not None:
                return GateDecision(allowed=False, reason="open_risk_breach", detail=breach)
            return GateDecision(
                allowed=decision.allowed,
                reason=decision.reason,
                detail=decision.detail,
            )

        return _gate

    def _account_open_risk_usd(self, account_id: str) -> float | None:
        """Sum of risk_at_entry_usd over OPEN trades on the account (journals).

        Returns None when the figure cannot be computed: the caller must fail
        closed, not treat an unreadable journal as "no open risk".
        """
        cfg = self.spawn_config
        if cfg is None or cfg.journals_engine is None:
            return 0.0
        try:
            from sqlalchemy import func, select
            from sqlalchemy.orm import Session

            from db.models import Trade

            with Session(cfg.journals_engine) as s:
                total = s.execute(
                    select(func.coalesce(func.sum(Trade.risk_at_entry_usd), 0.0)).where(
                        Trade.account_id == account_id, Trade.status == "open"
                    )
                ).scalar()
            return float(total or 0.0)
        except Exception as e:  # noqa: BLE001 â€” caller decides; here: unknown
            _log.warning("open-risk query failed for %s: %s", account_id, e)
            return None

    def _open_risk_breach(self, account_id: str, order, rules) -> str | None:  # noqa: ANN001
        """Return a detail string if this candidate would breach the account's open-risk
        budget, else None. Also raises a notify.send ALERT on breach (alerts-not-logs)."""
        cfg = self.spawn_config
        budget_pct = getattr(rules, "max_open_risk_pct", None)
        gov = cfg.risk_governor if cfg is not None else None
        if not budget_pct or gov is None:
            return None  # feature disabled (no budget / no governor) â†’ silent by design
        # FIX#5 (audit H4): the gate IS configured but cannot assess this order â€”
        # that used to "allow with a toast". An unassessable entry is exactly the
        # case the budget exists for, so deny.
        if order.est_entry_price is None:
            self._enqueue_publish(
                "notify.send",
                {
                    "severity": "warning",
                    "title": f"Trade blocked â€” open-risk unknown ({account_id})",
                    "body": f"{order.instrument}: no est_entry_price on the order â€” "
                    "open-risk budget cannot be assessed.",
                    "source": "open-risk-gate",
                },
            )
            return "no est_entry_price on the order â€” open-risk cannot be assessed"
        candidate = gov.risk_usd_for(
            broker=self._lookup_broker(account_id),
            instrument=order.instrument,
            lots=order.lots,
            entry=order.est_entry_price,
            stop=order.stop_price,
        )
        if candidate is None:
            self._enqueue_publish(
                "notify.send",
                {
                    "severity": "warning",
                    "title": f"Trade blocked â€” open-risk unpriceable ({account_id})",
                    "body": f"{order.instrument}: governor returned no risk figure.",
                    "source": "open-risk-gate",
                },
            )
            return "governor returned no risk figure for the candidate"
        open_risk = self._account_open_risk_usd(account_id)
        if open_risk is None:
            self._enqueue_publish(
                "notify.send",
                {
                    "severity": "warning",
                    "title": f"Trade blocked â€” open risk unreadable ({account_id})",
                    "body": f"{order.instrument}: journals query failed â€” refusing to "
                    "add risk while the existing exposure is unknown.",
                    "source": "open-risk-gate",
                },
            )
            return "open risk unknown (journals query failed)"
        budget_usd = budget_pct / 100.0 * DEFAULT_RISK_BASE_USD
        if open_risk + candidate <= budget_usd:
            return None
        detail = (
            f"open ${open_risk:.0f} + candidate ${candidate:.0f} > "
            f"budget ${budget_usd:.0f} ({budget_pct}% of base)"
        )
        self._enqueue_publish(
            "notify.send",
            {
                "severity": "warning",
                "title": f"Trade blocked â€” account open-risk budget ({account_id})",
                "body": f"{order.instrument}: {detail}",
                "source": "open-risk-gate",
            },
        )
        return detail

    def _inject_consult_runner(
        self,
        *,
        strategy: StrategyBase,
        strategy_id: str,
        instance_id: str,
        loaded: LoadedTemplate,
    ) -> None:
        """Set _consult_runner + per-type ConsultConfig + ids on a freshly-
        instantiated strategy IF:
          1. self._consult_runner is built (cache_engine wired on SpawnConfig)
          2. default_config.claude_consults has at least one type enabled

        Strategies whose template doesn't declare consults â€” or where the
        platform wasn't built with a cache_engine â€” keep the StrategyBase
        init defaults (runner=None), so self.claude_consult() returns
        fallback_disabled. No exception path, no warning spam.
        """
        if self._consult_runner is None:
            return

        consults = getattr(loaded.default_config, "claude_consults", None)
        if consults is None:
            return

        pre_trade = ConsultConfig(
            enabled=bool(getattr(consults.pre_trade, "enabled", False)),
            timeout_seconds=float(getattr(consults.pre_trade, "timeout_seconds", 5.0)),
            on_timeout=str(getattr(consults.pre_trade, "on_timeout", "approve")),
            on_error=str(getattr(consults.pre_trade, "on_error", "approve")),
            cache_ttl_seconds=int(getattr(consults.pre_trade, "cache_ttl_seconds", 3600)),
        )
        active_trade = ConsultConfig(
            enabled=bool(getattr(consults.active_trade, "enabled", False)),
            timeout_seconds=float(getattr(consults.active_trade, "timeout_seconds", 5.0)),
            on_timeout=str(getattr(consults.active_trade, "on_timeout", "approve")),
            on_error=str(getattr(consults.active_trade, "on_error", "approve")),
            cache_ttl_seconds=int(getattr(consults.active_trade, "cache_ttl_seconds", 3600)),
        )

        if not (pre_trade.enabled or active_trade.enabled):
            return  # no consults wanted, skip injection entirely

        strategy._consult_runner = self._consult_runner
        strategy._consult_pre_trade_config = pre_trade
        strategy._consult_active_trade_config = active_trade
        strategy._strategy_id_for_consult = strategy_id
        strategy._instance_id_for_consult = instance_id
        _log.info(
            "claude_consult runner injected for %s (pre=%s, active=%s)",
            instance_id,
            pre_trade.enabled,
            active_trade.enabled,
        )

    # ---------- Orchestrator â†’ bus event callbacks ----------

    def _on_instance_started_sync(self, instance_id: str, live: LiveInstance) -> None:
        self._enqueue_publish(
            f"strategy.state.{instance_id}",
            {
                "event": "started",
                "instance_id": instance_id,
                "ts_utc": datetime.now(tz=UTC).isoformat(),
            },
        )

    def _on_instance_stopped_sync(self, instance_id: str) -> None:
        self._enqueue_publish(
            f"strategy.state.{instance_id}",
            {
                "event": "stopped",
                "instance_id": instance_id,
                "ts_utc": datetime.now(tz=UTC).isoformat(),
            },
        )

    def _on_state_persisted_sync(self, instance_id: str, state: dict) -> None:
        # State publish is best-effort observability; skip extras like position objects
        self._enqueue_publish(
            f"strategy.state.{instance_id}",
            {
                "event": "persisted",
                "instance_id": instance_id,
                "ts_utc": datetime.now(tz=UTC).isoformat(),
                "state_summary": {
                    k: v
                    for k, v in state.items()
                    if isinstance(v, (str, int, float, bool, type(None)))
                },
            },
        )

    # ---------- Internals ----------

    def _enqueue_publish(self, topic: str, payload: dict) -> None:
        try:
            self._publish_queue.put_nowait((topic, payload))
        except asyncio.QueueFull:
            _log.warning("orchestrator publish queue full, dropping %s", topic)

    async def _publisher_loop(self) -> None:
        try:
            while True:
                topic, payload = await self._publish_queue.get()
                try:
                    await self.publish(topic, payload)
                except Exception as e:  # noqa: BLE001
                    _log.warning("publish %s failed: %s", topic, e)
        except asyncio.CancelledError:
            raise

    async def _strategy_heartbeat_loop(self) -> None:
        """Per-instance strategy heartbeat publish (separate from BaseWinglet's
        winglet-level heartbeat).

        NOTE: this MUST NOT be named `_heartbeat_loop` â€” that shadows
        BaseWinglet._heartbeat_loop (the winglet-level `winglet.<name>.heartbeat`
        publish that drives the UI module LED). The collision left the orchestrator
        LED grey/"never" despite running (fixed 2026-06-05).
        """
        try:
            while True:
                await asyncio.sleep(self.heartbeat_publish_interval_s)
                hbs = self.orchestrator.tick_heartbeats()
                for inst_id, hb in hbs.items():
                    self._enqueue_publish(
                        f"strategy.heartbeat.{inst_id}",
                        {
                            "instance_id": inst_id,
                            "ts_utc": datetime.now(tz=UTC).isoformat(),
                            "heartbeat": hb,
                        },
                    )
        except asyncio.CancelledError:
            raise

    async def _cache_janitor_loop(self) -> None:
        """Phase 7+ sub-7L (audit fix SEC4) â€” periodic eviction of expired
        Claude consult cache rows. Runs every `cache_janitor_interval_s`
        (default 1h). Closes the redaction privacy boundary: full prompts
        + responses live ONLY in cache.db with TTL eviction, so a row past
        its `expires_at` MUST be removed promptly.

        Best-effort: eviction failures are logged inside ClaudeConsultRunner
        and don't crash the janitor â€” the next tick retries.
        """
        if self._consult_runner is None:  # safety: shouldn't be scheduled
            return
        try:
            while True:
                await asyncio.sleep(self.cache_janitor_interval_s)
                try:
                    deleted = self._consult_runner.evict_expired()
                    if deleted > 0:
                        _log.info("consult-cache janitor: evicted %d expired rows", deleted)
                except Exception as e:  # noqa: BLE001
                    _log.warning("consult-cache janitor sweep failed: %s", e)
        except asyncio.CancelledError:
            raise


def _fill_event_from_payload(payload: dict) -> FillEvent | None:
    """Parse a strategy.trade_opened.<id> payload into a FillEvent.

    Returns None if required fields are missing â€” orchestrator just logs
    and drops in that case (observability tier, never crash).
    """
    try:
        fill_time = payload["fill_time"]
        if isinstance(fill_time, str):
            from datetime import datetime as _dt

            fill_time = _dt.fromisoformat(fill_time)
        return FillEvent(
            ticket_id=int(payload["ticket_id"]),
            trade_id=str(payload["trade_id"]),
            instrument=str(payload["instrument"]),
            direction=Direction(payload["direction"]),
            lots=float(payload["lots"]),
            fill_price=float(payload["fill_price"]),
            fill_time=fill_time,
            stop_price=float(payload["stop_price"]),
            target_price=float(payload["target_price"]),
            risk_at_entry_usd=float(payload["risk_at_entry_usd"]),
            target_at_entry_usd=float(payload["target_at_entry_usd"]),
            rr_at_entry=float(payload["rr_at_entry"]),
            commission_usd=float(payload["commission_usd"]),
            slippage_pips=float(payload.get("slippage_pips", 0.0)),
        )
    except (KeyError, ValueError, TypeError) as e:
        _log.warning("malformed strategy.trade_opened payload: %s", e)
        return None


def _close_event_from_payload(payload: dict) -> CloseEvent | None:
    try:
        exit_time = payload["exit_time"]
        if isinstance(exit_time, str):
            from datetime import datetime as _dt

            exit_time = _dt.fromisoformat(exit_time)
        return CloseEvent(
            ticket_id=int(payload["ticket_id"]),
            trade_id=str(payload["trade_id"]),
            instrument=str(payload["instrument"]),
            exit_price=float(payload["exit_price"]),
            exit_time=exit_time,
            exit_reason=str(payload["exit_reason"]),
            r_multiple=float(payload["r_multiple"]),
            pnl_usd=float(payload["pnl_usd"]),
        )
    except (KeyError, ValueError, TypeError) as e:
        _log.warning("malformed strategy.trade_closed payload: %s", e)
        return None


def _partial_close_event_from_payload(payload: dict) -> PartialCloseEvent | None:
    try:
        exit_time = payload["exit_time"]
        if isinstance(exit_time, str):
            from datetime import datetime as _dt

            exit_time = _dt.fromisoformat(exit_time)
        return PartialCloseEvent(
            ticket_id=int(payload["ticket_id"]),
            trade_id=str(payload["trade_id"]),
            instrument=str(payload["instrument"]),
            fraction_closed=float(payload["fraction_closed"]),
            closed_lots=float(payload["closed_lots"]),
            remaining_lots=float(payload["remaining_lots"]),
            exit_price=float(payload["exit_price"]),
            exit_time=exit_time,
            reason=str(payload.get("reason", "")),
            partial_pnl_usd=float(payload["partial_pnl_usd"]),
            partial_r_multiple=float(payload["partial_r_multiple"]),
        )
    except (KeyError, ValueError, TypeError) as e:
        _log.warning("malformed strategy.trade_partial_closed payload: %s", e)
        return None


def _modify_ack_event_from_payload(payload: dict) -> ModifyAckEvent | None:
    try:
        modified_at = payload["modified_at"]
        if isinstance(modified_at, str):
            from datetime import datetime as _dt

            modified_at = _dt.fromisoformat(modified_at)
        new_sl = payload.get("new_stop_price")
        new_tp = payload.get("new_target_price")
        return ModifyAckEvent(
            ticket_id=int(payload["ticket_id"]),
            trade_id=str(payload["trade_id"]),
            instrument=str(payload["instrument"]),
            new_stop_price=float(new_sl) if new_sl is not None else None,
            new_target_price=float(new_tp) if new_tp is not None else None,
            modified_at=modified_at,
            reason=str(payload.get("reason", "")),
        )
    except (KeyError, ValueError, TypeError) as e:
        _log.warning("malformed strategy.trade_modified payload: %s", e)
        return None


def _order_modify_ack_event_from_payload(payload: dict) -> OrderModifyAckEvent | None:
    """Parse strategy.order_modified.<id> payload into OrderModifyAckEvent.

    Phase 7+ sub-7h (P10). Pending-order modify ack â€” distinct from
    trade_modified (open-position SL/TP). Each new_* field is either the new
    value (already mutated server-side) or None = unchanged in this call.
    """
    try:
        modified_at = payload["modified_at"]
        if isinstance(modified_at, str):
            from datetime import datetime as _dt

            modified_at = _dt.fromisoformat(modified_at)
        new_limit = payload.get("new_limit_price")
        new_trigger = payload.get("new_stop_trigger_price")
        new_sl = payload.get("new_stop_price")
        new_tp = payload.get("new_target_price")
        new_exp = payload.get("new_expires_after_bars")
        return OrderModifyAckEvent(
            ticket_id=int(payload["ticket_id"]),
            instrument=str(payload["instrument"]),
            new_limit_price=float(new_limit) if new_limit is not None else None,
            new_stop_trigger_price=(float(new_trigger) if new_trigger is not None else None),
            new_stop_price=float(new_sl) if new_sl is not None else None,
            new_target_price=float(new_tp) if new_tp is not None else None,
            new_expires_after_bars=int(new_exp) if new_exp is not None else None,
            modified_at=modified_at,
            reason=str(payload.get("reason", "")),
        )
    except (KeyError, ValueError, TypeError) as e:
        _log.warning("malformed strategy.order_modified payload: %s", e)
        return None


def _news_event_from_payload(payload: dict) -> NewsEvent | None:
    """Parse news.event_imminent.<id> payload into a NewsEvent dataclass.

    Returns None on malformed input (logged + dropped, never raises).
    """
    try:
        from datetime import datetime as _dt

        scheduled_at = payload["scheduled_at"]
        if isinstance(scheduled_at, str):
            scheduled_at = _dt.fromisoformat(scheduled_at)
        if scheduled_at.tzinfo is None:
            scheduled_at = scheduled_at.replace(tzinfo=UTC)

        win_start = payload["restriction_window_start"]
        if isinstance(win_start, str):
            win_start = _dt.fromisoformat(win_start)
        if win_start.tzinfo is None:
            win_start = win_start.replace(tzinfo=UTC)

        win_end = payload["restriction_window_end"]
        if isinstance(win_end, str):
            win_end = _dt.fromisoformat(win_end)
        if win_end.tzinfo is None:
            win_end = win_end.replace(tzinfo=UTC)

        now = datetime.now(tz=UTC)
        seconds_until = int((scheduled_at - now).total_seconds())

        currencies = tuple(str(c).upper() for c in payload.get("currencies") or [])
        return NewsEvent(
            event_id=str(payload["event_id"]),
            event_name=str(payload["event_name"]),
            impact=str(payload.get("impact", "")),
            currencies=currencies,
            scheduled_at=scheduled_at,
            seconds_until=seconds_until,
            is_restricted=bool(payload.get("is_restricted", True)),
            restriction_window_start=win_start,
            restriction_window_end=win_end,
        )
    except (KeyError, ValueError, TypeError) as e:
        _log.warning("malformed news.event_imminent payload: %s", e)
        return None


def _candle_matches_subscriptions(
    symbol: str,
    timeframe_str: str,
    subscriptions: set[tuple[str, str]],
) -> bool:
    """Check if a candle should be routed to a strategy given its subscriptions.

    Phase 7c (P6) â€” per-(instrument, timeframe) filter. Subscription tuples:
      - (instrument, "*") = legacy wildcard, accepts all timeframes for that instrument
      - (instrument, timeframe) = strict filter
    """
    if (symbol, timeframe_str) in subscriptions:
        return True
    return (symbol, "*") in subscriptions
