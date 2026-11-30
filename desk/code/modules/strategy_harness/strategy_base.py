"""StrategyBase — abstract base class every strategy template subclasses.

Pure ABC: zero helper logic. Strategies pull in helpers from
desk/strategies/_shared/ explicitly. This forces strategy authors to be
explicit about what they use; we avoid a god-class mixin that hides
behavior.

Lifecycle invocation order (orchestrator calls these):
  __init__(instance_path)
  init()                  → returns True on success
  start(account_handle)   → begin trading
  ...event handlers fire (on_candle, on_news_event, etc.)...
  stop() or kill()        → shutdown

Critical rule (§4): NEVER call time.time() or datetime.now() inside
event handlers. Use event timestamps for all time-based logic, so paper
and (future) backtest replay stay deterministic.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from modules.candle_importer.models import Bar

    from .account_handle import AccountHandle, PositionUpdateEvent


class StrategyBase(ABC):
    """7-method interface per STRATEGY_TEMPLATE_GUIDE §4.

    Subclasses MUST set these class-level attributes:
      name             — str, matches folder name (e.g. "audusd-asia")
      magic_base       — int, template family base (Phase 9 D2). Spawned
                         instances get a UNIQUE per-instance magic from a band
                         around this base; the strategy never tags orders with
                         the base itself.
      template_version — semver string
    """

    name: str
    magic_base: int
    template_version: str

    def __init__(self, instance_path: str | Path) -> None:
        self.instance_path: Path = Path(instance_path)
        self.account: AccountHandle | None = None
        self.config: dict[str, Any] = {}
        self.state: dict[str, Any] = {}
        # Phase 7+ (P5) — Claude consult runner. Orchestrator injects post-init
        # if strategy declares claude_consults.<type>.enabled=true; otherwise
        # stays None and `claude_consult()` returns a fallback_disabled decision.
        self._consult_runner: Any | None = None
        self._consult_pre_trade_config: Any | None = None
        self._consult_active_trade_config: Any | None = None
        self._strategy_id_for_consult: str = ""
        self._instance_id_for_consult: str = ""

    # ---------- 7-method interface (mandatory) ----------

    @abstractmethod
    def init(self) -> bool:
        """Read config + validate + prepare resources. Called once before
        start(). Return True on success; False halts lifecycle.
        """

    @abstractmethod
    def start(self, account_handle: AccountHandle) -> bool:
        """Attach to account + begin trading. Return True on success."""

    @abstractmethod
    def stop(self) -> bool:
        """Clean shutdown — save state. Does NOT auto-close positions."""

    @abstractmethod
    def kill(self) -> bool:
        """Emergency: close all positions immediately. Used by crisis_module
        kill_all path + orchestrator on unrecoverable error.
        """

    @abstractmethod
    def heartbeat(self) -> dict[str, Any]:
        """Return health JSON every ~30s. Required fields:
            status         — str (running/paused/error)
            last_action    — str
            open_positions_count — int
        Optional: memory_mb, cpu_percent, custom extras.
        """

    @abstractmethod
    def get_state(self) -> dict[str, Any]:
        """Return full state dict for platform polling + atomic state.json
        persistence. Must be JSON-serializable.
        """

    @abstractmethod
    def update_config(self, diff: dict[str, Any]) -> bool:
        """Hot-reload bucket-B params. Reject bucket-A overrides (return
        False + log). Called by orchestrator on `config.update.<instance_id>`
        bus event.
        """

    @abstractmethod
    def on_position_update(self, event: PositionUpdateEvent) -> None:
        """Receive fill / close / rejection events for orders this strategy
        placed. REQUIRED in interface v2 (Phase 6d.3+).

        `event` is one of:
          - FillEvent       — order filled at fill_price / fill_time. Strategy
                              stores the ticket_id for later close calls.
          - CloseEvent      — position closed (SL/TP/manual/crisis/timeout).
                              Strategy clears its open-position state.
          - RejectedSignal  — order rejected before fill (gate, spread, etc.).
                              Strategy may retry or abandon.

        Dispatch via `isinstance(event, FillEvent)` etc. Strategies that
        pyramid or trail must wire their leg management here.
        """

    # ---------- Event handlers (optional, default no-op) ----------
    # B027 suppressed: these are intentionally non-abstract — strategies
    # override only the handlers they care about. Default no-op is correct.

    def on_candle(self, candle: Bar) -> None:  # noqa: B027
        """Signal detection + decision on bar close. Default: no-op."""

    def on_news_event(self, event: Any) -> None:  # noqa: B027
        """Restricted-event / closing-only handler. Default: no-op."""

    def on_crisis(self, mode: str) -> None:
        """Crisis-module signal. `mode` ∈ {kill_all, kick_credentials, nuclear}.
        Default: call kill() on kill_all, ignore others.
        """
        if mode == "kill_all":
            self.kill()

    # ---------- Claude consults (Phase 7+ P5, optional) ----------

    def claude_consult(self, setup: dict) -> Any:
        """Synchronous pre-trade Claude consult — returns ConsultDecision.

        Strategies that declare `claude_consults.pre_trade.enabled=true` in
        their module.json get a real runner injected by the orchestrator at
        spawn time. Calling this method:
          1. Checks cache.db.claude_consult_cache for a matching hash
          2. On miss, runs `claude -p` subprocess with configurable timeout
          3. Returns ConsultDecision (always — never raises; fallback covers errors)

        For strategies without consults enabled (V17 ship config, dummy
        fixture, etc.), this method returns immediately with
        ConsultDecision(approved=True, source="fallback_disabled") and
        no subprocess / cache I/O happens.

        Use in on_candle:
            decision = self.claude_consult({
                "instrument": candle.symbol,
                "direction": "long",
                "entry": candle.close,
                ...
            })
            if decision.approved:
                self.account.place_order(...)

        NB: blocking call. Subprocess can pause the strategy for up to
        `timeout_seconds` (default 5s) on cache misses. For latency-sensitive
        signals, consider declaring consult `on_timeout="approve"` so a
        timeout doesn't permanently skip the trade.
        """
        # Lazy import to keep StrategyBase free of optional deps
        from .account_handle import ConsultDecision

        if self._consult_runner is None:
            # Either disabled or runner not yet injected → fallback approve
            return ConsultDecision(
                approved=True,
                reason="Claude consults not enabled or runner not injected",
                confidence=None,
                source="fallback_disabled",
                latency_ms=0,
            )
        return self._consult_runner.run_consult(
            strategy_id=self._strategy_id_for_consult,
            instance_id=self._instance_id_for_consult,
            setup=setup,
            config=self._consult_pre_trade_config,
        )

    def claude_consult_active_trade(self, setup: dict) -> Any:
        """Synchronous active-trade Claude consult — returns ConsultDecision.

        Same plumbing as `claude_consult` but uses the active-trade ConsultConfig
        (separate enable flag, timeout, etc.). Call this from your strategy's
        periodic check loop (NOT every candle — typical: every N bars or on
        defined trigger events like "price hit fib 0.5") to ask Claude
        whether to manage the position (move SL, partial close, etc.).

        Setup dict should include current position context (entry, current price,
        time in trade, unrealized PnL) so Claude can reason about it.

        Returns ConsultDecision. If active-trade consults are disabled or no
        runner is wired, returns fallback_disabled approve.
        """
        from .account_handle import ConsultDecision

        if self._consult_runner is None:
            return ConsultDecision(
                approved=True,
                reason="Claude consults not enabled or runner not injected",
                confidence=None,
                source="fallback_disabled",
                latency_ms=0,
            )
        return self._consult_runner.run_consult(
            strategy_id=self._strategy_id_for_consult,
            instance_id=self._instance_id_for_consult,
            setup=setup,
            config=self._consult_active_trade_config,
        )
