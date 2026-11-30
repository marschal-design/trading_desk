"""Strategy replay engine (Phase 7 sub-7L audit fix V2).

Boots a `StrategyBase`-derived strategy against a `pandas.DataFrame` of
bars at high speed. Drives `on_candle` per close, simulates fills /
SL / TP / partial closes via a minimal in-memory `AccountHandle`, and
outputs a `pandas.DataFrame` of completed trades with columns matching
the research V17 schema so reconciliation comparison is straightforward.

This is the platform-side counterpart to `research/_shared/
backtest_runner.py` — same input contract (bars + strategy + costs),
same trade-row output. Used to verify that a ported V2 strategy
template reproduces its research-side backtest within ±2% total R
(PHASE7 §7k acceptance criterion).

Scope (MVP):
  - All 5 OrderType variants from sub-7h (MARKET + 4 LIMIT/STOP)
  - SL/TP intra-bar exits with slippage
  - Time-stop (max_bars_in_trade)
  - Partial close + modify_position (BE moves, trailing stops)
  - Synchronous fill semantics matching paper-trader (next-bar-open
    for MARKET + STOP-after-trigger, exact-price for LIMIT)

NOT in scope: news force-close, spread gate, claude consults — those
are runtime concerns; the replay engine is for deterministic backtest
reconciliation, not for testing news / live broker behavior.

CLI:
  python -m scripts.replay_strategy \\
    --template desk/strategies/sol-liquidity-sweep-reversion \\
    --bars research/_data/binance_1m/SOLUSDT_1m_2024-04-26_to_2026-04-26.csv \\
    --out /tmp/replay_v17.csv \\
    --cost-bps 10.0 --slippage-bps 2.0
"""

from __future__ import annotations

import argparse
import importlib.util
import logging
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Phase 7k.6: templates with `shared_library_deps` import `strategies._shared.*`
# at module-load time. Dynamic strategy.py load via importlib.util needs `desk/`
# on sys.path before exec_module. Pyproject pytest config adds it; standalone
# `-m scripts.X` invocation doesn't. Mirror of register_template.py fix.
_DESK_ROOT = Path(__file__).resolve().parents[2]  # desk/ (parent of desk/code/)
if str(_DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(_DESK_ROOT))

import pandas as pd  # noqa: E402

# Local import paths — added when running as `python -m scripts.replay_strategy`
# from `desk/code/`. When invoked from elsewhere caller MUST set PYTHONPATH.
from modules.candle_importer.models import Bar, Timeframe  # noqa: E402
from modules.strategy_harness import (  # noqa: E402
    AccountInfo,
    CloseEvent,
    Direction,
    FillEvent,
    ModifyAckEvent,
    OrderRequest,
    OrderType,
    PartialCloseEvent,
    PendingFill,
    PositionInfo,
    RejectedSignal,
    StrategyBase,
)

_log = logging.getLogger(__name__)


# Multi-TF dispatch ordering (sub-7k.6): on tied close_time, longer TF fires
# FIRST so HTF context is updated before primary TF logic runs.
# Lower value = higher priority (longer TF).
_TF_PRIORITY: dict[Timeframe, int] = {
    Timeframe.D1: 0,
    Timeframe.H4: 1,
    Timeframe.H1: 2,
    Timeframe.M15: 3,
    Timeframe.M5: 4,
    Timeframe.M1: 5,
}

# Bar duration per TF (used to compute close_time for sort ordering).
_TF_MINUTES: dict[Timeframe, int] = {
    Timeframe.M1: 1,
    Timeframe.M5: 5,
    Timeframe.M15: 15,
    Timeframe.H1: 60,
    Timeframe.H4: 240,
    Timeframe.D1: 1440,
}


# ---------- Costs (matches research/_shared/backtest_runner.py convention) ----------


@dataclass(frozen=True)
class ReplayCosts:
    """Cost model for replay simulation.

    cost_bps: round-trip cost in basis points (1 bps = 0.01%). Split
              50/50 between entry + exit for r_net computation.
    slippage_bps: per-fill slippage in bps. Applied at MARKET + STOP fills,
                  NOT at LIMIT fills (per locked-7h decision #1).
    """

    cost_bps: float = 10.0
    slippage_bps: float = 2.0

    def slippage_frac(self) -> float:
        return self.slippage_bps / 10_000.0

    def cost_r_per_trade(self, *, stop_distance_frac: float) -> float:
        """Round-trip cost expressed in R-multiples.

        For a trade with stop_distance / entry = stop_distance_frac:
            cost_in_price = entry × (cost_bps / 10_000)
            cost_in_R = cost_in_price / (entry × stop_distance_frac)
                      = cost_bps / (10_000 × stop_distance_frac)
        """
        if stop_distance_frac <= 0:
            return 0.0
        return self.cost_bps / (10_000.0 * stop_distance_frac)


# ---------- Internal mirrors of paper-trader's _PendingOrder + _OpenPosition ----------


@dataclass
class _ReplayPending:
    ticket_id: int
    order: OrderRequest
    queued_at: datetime
    bars_seen_since_queue: int = 0
    triggered_at_bar_time: datetime | None = None


@dataclass
class _ReplayOpen:
    ticket_id: int
    trade_id: str
    instrument: str
    direction: str
    lots: float
    original_lots: float
    entry_price: float
    stop_price: float
    target_price: float
    entry_time: datetime
    entry_bar_idx: int
    max_bars_in_trade: int | None
    bars_seen_since_fill: int = 0
    partial_taken: bool = False
    realized_pnl_r: float = 0.0  # accumulated R from partials
    # Risk denominator (entry - initial stop), FIXED at fill + on real stop
    # updates, but NOT on BE-moves (stop→entry). All R is relative to this, so a
    # BE-move (which zeroes |entry-stop|) does not corrupt remaining-leg R.
    # Mirrors research's pos["risk_per_unit"]. 0.0 = fall back to |entry-stop|.
    risk_per_unit: float = 0.0
    # Engine-native partial-TP (set via modify_position). Filled intrabar at the
    # exact partial_tp_price BEFORE SL/TP (mirrors research _check_exit ordering).
    partial_tp_price: float | None = None
    partial_tp_fraction: float = 0.0
    move_sl_to_be_after_partial: bool = False


# ---------- Replay AccountHandle ----------


class _ReplayAccountHandle:
    """Minimal AccountHandle implementation for replay mode.

    Synchronous fills + event dispatch back to the strategy. Maintains
    pending + open + completed records that the engine drains at the
    end of the run.
    """

    def __init__(
        self,
        *,
        account_id: str = "replay",
        costs: ReplayCosts | None = None,
        initial_balance: float = 100_000.0,
        engine: ReplayEngine | None = None,
    ) -> None:
        self._account_id = account_id
        self._account_type = "paper"
        self.costs = costs or ReplayCosts()
        self.initial_balance = initial_balance
        self.engine = engine  # back-ref for trade-completion callbacks
        self._next_ticket = 1000
        self._pending: dict[int, _ReplayPending] = {}
        self._open: dict[int, _ReplayOpen] = {}
        self._strategy: StrategyBase | None = None

    def attach_strategy(self, strategy: StrategyBase) -> None:
        self._strategy = strategy

    # ----- AccountHandle Protocol -----

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def account_type(self) -> str:
        return self._account_type

    def place_order(self, order: OrderRequest) -> PendingFill:
        ticket_id = self._next_ticket
        self._next_ticket += 1
        # Queue under "now" = the current bar time the engine is processing.
        # Engine pokes this via _current_bar_time before driving on_candle.
        queued_at = self.engine._current_bar_time if self.engine else datetime.now(tz=UTC)
        self._pending[ticket_id] = _ReplayPending(
            ticket_id=ticket_id,
            order=order,
            queued_at=queued_at,
        )
        return PendingFill(
            ticket_id=ticket_id,
            instrument=order.instrument,
            direction=order.direction,
            lots=order.lots,
        )

    def close_position(self, ticket: int, reason: str, fraction: float = 1.0) -> PendingFill:
        pos = self._open.get(ticket)
        if pos is None:
            self._dispatch(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument="",
                    reason="unknown_ticket",
                    detail="",
                )
            )
            return PendingFill(ticket_id=ticket, instrument="", direction=Direction.LONG, lots=0.0)
        if not (0.0 < fraction <= 1.0):
            self._dispatch(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument=pos.instrument,
                    reason="invalid_fraction",
                    detail=f"fraction={fraction}",
                )
            )
            return PendingFill(
                ticket_id=ticket,
                instrument=pos.instrument,
                direction=Direction(pos.direction),
                lots=pos.lots,
            )
        # Close immediately at the engine's "current close" (close of the bar
        # the strategy is currently processing) — simpler than next-bar-open
        # for replay, OK because we're driving deterministic bars.
        if self.engine is None or self.engine._current_close is None:
            return PendingFill(
                ticket_id=ticket,
                instrument=pos.instrument,
                direction=Direction(pos.direction),
                lots=pos.lots,
            )
        close_price = self.engine._current_close
        # Apply exit slippage
        slip = self.costs.slippage_frac() * close_price
        exit_price = close_price - slip if pos.direction == "long" else close_price + slip
        if fraction >= 1.0:
            self._finalize_full_close(pos, exit_price, reason)
        else:
            self._finalize_partial_close(pos, exit_price, reason, fraction)
        return PendingFill(
            ticket_id=ticket,
            instrument=pos.instrument,
            direction=Direction(pos.direction),
            lots=pos.lots * fraction,
        )

    def modify_position(
        self,
        ticket: int,
        stop_price: float | None = None,
        target_price: float | None = None,
        reason: str = "",
        *,
        partial_tp_price: float | None = None,
        partial_tp_fraction: float | None = None,
        move_sl_to_be_after_partial: bool | None = None,
    ) -> PendingFill:
        pos = self._open.get(ticket)
        if pos is None:
            self._dispatch(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument="",
                    reason="unknown_ticket",
                    detail="",
                )
            )
            return PendingFill(ticket_id=ticket, instrument="", direction=Direction.LONG, lots=0.0)
        if stop_price is None and target_price is None and partial_tp_price is None:
            self._dispatch(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument=pos.instrument,
                    reason="modify_no_change",
                    detail="",
                )
            )
            return PendingFill(
                ticket_id=ticket,
                instrument=pos.instrument,
                direction=Direction(pos.direction),
                lots=pos.lots,
            )
        if stop_price is not None:
            pos.stop_price = stop_price
            # Update the risk anchor on a REAL stop set (e.g. on_fill's fill-anchored
            # SL), but NOT on a BE-move (stop≈entry) — that must not zero the R
            # denominator. Mirrors research keeping risk_per_unit fixed across BE.
            if abs(stop_price - pos.entry_price) > 1e-9 * max(1.0, abs(pos.entry_price)):
                pos.risk_per_unit = abs(pos.entry_price - stop_price)
        if target_price is not None:
            pos.target_price = target_price
        if partial_tp_price is not None:
            pos.partial_tp_price = partial_tp_price
            if partial_tp_fraction is not None:
                pos.partial_tp_fraction = partial_tp_fraction
            if move_sl_to_be_after_partial is not None:
                pos.move_sl_to_be_after_partial = move_sl_to_be_after_partial
        self._dispatch(
            ModifyAckEvent(
                ticket_id=ticket,
                trade_id=pos.trade_id,
                instrument=pos.instrument,
                new_stop_price=stop_price,
                new_target_price=target_price,
                modified_at=self.engine._current_bar_time if self.engine else datetime.now(tz=UTC),
                reason=reason,
            )
        )
        return PendingFill(
            ticket_id=ticket,
            instrument=pos.instrument,
            direction=Direction(pos.direction),
            lots=pos.lots,
        )

    def cancel_order(self, ticket: int, reason: str = "") -> PendingFill:
        po = self._pending.pop(ticket, None)
        if po is None:
            self._dispatch(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument="",
                    reason="unknown_ticket",
                    detail="",
                )
            )
        else:
            self._dispatch(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument=po.order.instrument,
                    reason="cancelled_by_strategy",
                    detail=reason,
                )
            )
        return PendingFill(ticket_id=ticket, instrument="", direction=Direction.LONG, lots=0.0)

    def modify_order(
        self,
        ticket: int,
        limit_price: float | None = None,
        stop_trigger_price: float | None = None,
        stop_price: float | None = None,
        target_price: float | None = None,
        expires_after_bars: int | None = None,
        reason: str = "",
    ) -> PendingFill:
        po = self._pending.get(ticket)
        if po is None:
            self._dispatch(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument="",
                    reason="unknown_ticket",
                    detail="",
                )
            )
            return PendingFill(ticket_id=ticket, instrument="", direction=Direction.LONG, lots=0.0)
        # Mutate the held OrderRequest fields by replacing the dataclass
        from dataclasses import replace

        po.order = replace(
            po.order,
            limit_price=limit_price if limit_price is not None else po.order.limit_price,
            stop_trigger_price=stop_trigger_price
            if stop_trigger_price is not None
            else po.order.stop_trigger_price,
            stop_price=stop_price if stop_price is not None else po.order.stop_price,
            target_price=target_price if target_price is not None else po.order.target_price,
            expires_after_bars=expires_after_bars
            if expires_after_bars is not None
            else po.order.expires_after_bars,
        )
        if stop_trigger_price is not None:
            po.triggered_at_bar_time = None  # reset trigger on mod (MT5 semantic)
        return PendingFill(
            ticket_id=ticket,
            instrument=po.order.instrument,
            direction=po.order.direction,
            lots=po.order.lots,
        )

    def get_open_positions(self) -> list[PositionInfo]:
        out = []
        for p in self._open.values():
            out.append(
                PositionInfo(
                    ticket=p.ticket_id,
                    trade_id=p.trade_id,
                    instrument=p.instrument,
                    direction=Direction(p.direction),
                    lots=p.lots,
                    entry_price=p.entry_price,
                    current_price=p.entry_price,  # replay doesn't track tick-by-tick
                    stop_price=p.stop_price,
                    target_price=p.target_price,
                    unrealized_pnl_usd=0.0,
                    opened_at=p.entry_time,
                )
            )
        return out

    def get_account_state(self) -> AccountInfo:
        return AccountInfo(
            account_id=self._account_id,
            balance=self.initial_balance,
            equity=self.initial_balance,
            margin=0.0,
            free_margin=self.initial_balance,
            margin_level_pct=0.0,
            floating_pnl_usd=0.0,
            open_positions_count=len(self._open),
            snapshot_time=self.engine._current_bar_time if self.engine else datetime.now(tz=UTC),
        )

    # ----- Internal helpers -----

    def _dispatch(self, event: Any) -> None:
        if self._strategy is not None:
            try:
                self._strategy.on_position_update(event)
            except Exception as e:  # noqa: BLE001
                _log.warning("strategy.on_position_update raised: %s", e)

    def _finalize_full_close(self, pos: _ReplayOpen, exit_price: float, reason: str) -> None:
        """Compute trade outcome + dispatch CloseEvent + record in engine."""
        bar_time = self.engine._current_bar_time if self.engine else datetime.now(tz=UTC)
        bar_idx = self.engine._current_bar_idx if self.engine else 0
        r_gross_remaining = self._compute_r_gross(pos, exit_price)
        # Full close R includes any prior partials
        total_r_gross = pos.realized_pnl_r + r_gross_remaining * (pos.lots / pos.original_lots)
        stop_distance_frac = abs(pos.entry_price - pos.stop_price) / pos.entry_price
        cost_r = self.costs.cost_r_per_trade(stop_distance_frac=stop_distance_frac)
        r_net = total_r_gross - cost_r
        if self.engine is not None:
            self.engine._record_trade(
                instrument=pos.instrument,
                direction=pos.direction,
                entry_bar_idx=pos.entry_bar_idx,
                entry_time=pos.entry_time,
                entry_price=pos.entry_price,
                stop=pos.stop_price,
                target=pos.target_price,
                exit_bar_idx=bar_idx,
                exit_time=bar_time,
                exit_price=exit_price,
                exit_reason=reason,
                r_gross=total_r_gross,
                cost_r=cost_r,
                r_net=r_net,
            )
        del self._open[pos.ticket_id]
        self._dispatch(
            CloseEvent(
                ticket_id=pos.ticket_id,
                trade_id=pos.trade_id,
                instrument=pos.instrument,
                exit_price=exit_price,
                exit_time=bar_time,
                exit_reason=reason,
                r_multiple=r_net,
                pnl_usd=r_net * 1000.0,  # 1R = $1000 convention
            )
        )

    def _finalize_partial_close(
        self, pos: _ReplayOpen, exit_price: float, reason: str, fraction: float
    ) -> None:
        closed_lots = pos.lots * fraction
        remaining_lots = pos.lots - closed_lots
        r_partial = self._compute_r_gross(pos, exit_price) * fraction
        pos.realized_pnl_r += r_partial * (pos.lots / pos.original_lots)
        pos.lots = remaining_lots
        pos.partial_taken = True
        bar_time = self.engine._current_bar_time if self.engine else datetime.now(tz=UTC)
        self._dispatch(
            PartialCloseEvent(
                ticket_id=pos.ticket_id,
                trade_id=pos.trade_id,
                instrument=pos.instrument,
                fraction_closed=fraction,
                closed_lots=closed_lots,
                remaining_lots=remaining_lots,
                exit_price=exit_price,
                exit_time=bar_time,
                reason=reason,
                partial_pnl_usd=r_partial * 1000.0,
                partial_r_multiple=r_partial,
            )
        )

    @staticmethod
    def _compute_r_gross(pos: _ReplayOpen, exit_price: float) -> float:
        """R relative to FIXED risk-at-entry (not the live stop, which a BE-move
        may have collapsed to entry)."""
        stop_dist = (
            pos.risk_per_unit if pos.risk_per_unit > 0 else abs(pos.entry_price - pos.stop_price)
        )
        if stop_dist == 0:
            return 0.0
        if pos.direction == "long":
            return (exit_price - pos.entry_price) / stop_dist
        return (pos.entry_price - exit_price) / stop_dist


# ---------- Replay engine ----------


@dataclass
class _TradeRecord:
    instrument: str
    direction: str
    entry_bar_idx: int
    entry_time: datetime
    entry_price: float
    stop: float
    target: float
    exit_bar_idx: int
    exit_time: datetime
    exit_price: float
    exit_reason: str
    r_gross: float
    cost_r: float
    r_net: float


class ReplayEngine:
    """Drive a `StrategyBase` against a bars DataFrame; collect trades."""

    def __init__(
        self,
        *,
        costs: ReplayCosts | None = None,
        initial_balance: float = 100_000.0,
        instrument: str = "SOLUSD",
        timeframe: Timeframe = Timeframe.M5,
    ) -> None:
        self.costs = costs or ReplayCosts()
        self.initial_balance = initial_balance
        self.instrument = instrument
        self.timeframe = timeframe
        self._trades: list[_TradeRecord] = []
        self._current_bar_time: datetime = datetime.now(tz=UTC)
        self._current_bar_idx: int = 0
        self._current_close: float | None = None

    def run(
        self,
        strategy: StrategyBase,
        bars_df: pd.DataFrame,
        *,
        is_oos_split_idx: int | None = None,
    ) -> pd.DataFrame:
        """Single-TF run — delegates to run_multi_tf for unified code path.

        Backwards-compat entry point: feeds only the engine's primary timeframe.
        Use run_multi_tf directly when strategy needs HTF context (e.g. V17).

        Columns: strategy, setup_kind, direction, entry_bar_idx, entry_time,
        entry_price, stop, target, rr, exit_bar_idx, exit_time, exit_price,
        exit_reason, r_gross, cost_r, r_net, is_oos.
        """
        return self.run_multi_tf(
            strategy,
            bars_by_tf={self.timeframe: bars_df},
            primary_tf=self.timeframe,
            is_oos_split_idx=is_oos_split_idx,
        )

    def run_multi_tf(
        self,
        strategy: StrategyBase,
        bars_by_tf: dict[Timeframe, pd.DataFrame],
        *,
        primary_tf: Timeframe | None = None,
        is_oos_split_idx: int | None = None,
    ) -> pd.DataFrame:
        """Drive a strategy with multi-TF bar inputs (sub-7k.6).

        bars_by_tf: dict of {Timeframe: DataFrame with open_time_utc + OHLCV}.
                    Each TF stream merged + chronologically dispatched.

        primary_tf: which TF drives the SL/TP/pending-fill engine. Defaults to
                    self.timeframe. HTF bars (non-primary) only feed strategy
                    context via on_candle — no exit checks or fills triggered.

        Ordering convention: bars dispatched by CLOSE time (open_time +
        tf_duration). On tied close times, longer TF fires first so HTF
        context is current when primary TF logic runs (per V17 requirement).

        entry_bar_idx in output trades = index in the PRIMARY TF stream
        (consistent with single-TF run() semantics).
        """
        if not bars_by_tf:
            raise ValueError("bars_by_tf is empty")
        primary = primary_tf if primary_tf is not None else self.timeframe
        if primary not in bars_by_tf:
            raise ValueError(
                f"primary_tf {primary!r} not in bars_by_tf keys {list(bars_by_tf.keys())!r}"
            )

        handle = _ReplayAccountHandle(
            costs=self.costs,
            initial_balance=self.initial_balance,
            engine=self,
        )
        handle.attach_strategy(strategy)
        if not strategy.init():
            raise RuntimeError("strategy.init() returned False")
        if not strategy.start(handle):
            raise RuntimeError("strategy.start() returned False")

        # Build unified dispatch list: (close_time, tf_priority, tf, row)
        merged: list[tuple[datetime, int, Timeframe, Any]] = []
        for tf, df in bars_by_tf.items():
            duration_min = _TF_MINUTES[tf]
            priority = _TF_PRIORITY[tf]
            for row in df.itertuples(index=False):
                t = self._parse_row_time(row)
                close_time = t + pd.Timedelta(minutes=duration_min)
                merged.append((close_time, priority, tf, row))
        merged.sort(key=lambda x: (x[0], x[1]))

        primary_bar_idx = 0
        for _close_time, _prio, tf, row in merged:
            bar = self._row_to_bar(row, primary_bar_idx, timeframe=tf)
            self._current_bar_time = bar.open_time_utc
            self._current_close = bar.close

            is_primary = tf == primary
            if is_primary:
                self._current_bar_idx = primary_bar_idx
                # 1. Drive pending order queue (fills before strategy sees bar)
                self._process_pending_for_bar(handle, bar, primary_bar_idx)
                # 2. Check SL/TP/timestop on open positions
                self._check_exits_for_bar(handle, bar, primary_bar_idx)

            # 3. Strategy sees the bar last (HTF bars only update context)
            try:
                strategy.on_candle(bar)
            except Exception as e:  # noqa: BLE001
                _log.warning(
                    "strategy.on_candle(%s) raised at primary_idx=%d: %s",
                    tf,
                    primary_bar_idx,
                    e,
                )

            if is_primary:
                primary_bar_idx += 1

        # Force-close any positions still open at end of run
        if self._current_close is not None:
            for pos in list(handle._open.values()):
                handle._finalize_full_close(pos, self._current_close, "end_of_data")

        strategy.stop()

        # Convert trades to DataFrame in research schema
        rows = []
        for t in self._trades:
            rr = (
                abs(t.target - t.entry_price) / abs(t.entry_price - t.stop)
                if t.stop != t.entry_price
                else 0.0
            )
            is_oos = (
                "OOS"
                if (is_oos_split_idx is not None and t.entry_bar_idx >= is_oos_split_idx)
                else "IS"
            )
            rows.append(
                {
                    "strategy": strategy.name,
                    "setup_kind": strategy.name,
                    "direction": t.direction,
                    "entry_bar_idx": t.entry_bar_idx,
                    "entry_time": t.entry_time,
                    "entry_price": t.entry_price,
                    "stop": t.stop,
                    "target": t.target,
                    "rr": rr,
                    "exit_bar_idx": t.exit_bar_idx,
                    "exit_time": t.exit_time,
                    "exit_price": t.exit_price,
                    "exit_reason": t.exit_reason,
                    "r_gross": t.r_gross,
                    "cost_r": t.cost_r,
                    "r_net": t.r_net,
                    "is_oos": is_oos,
                }
            )
        return pd.DataFrame(rows)

    # ----- Internals -----

    def _parse_row_time(self, row) -> datetime:
        """Extract + normalize the bar's open_time_utc from a DataFrame row."""
        time_val = getattr(row, "open_time_utc", None) or getattr(row, "time", None)
        if time_val is None:
            raise ValueError("row missing `time` or `open_time_utc` column")
        if isinstance(time_val, str):
            time_val = datetime.fromisoformat(time_val)
        if hasattr(time_val, "to_pydatetime"):  # pandas Timestamp
            time_val = time_val.to_pydatetime()
        if time_val.tzinfo is None:
            time_val = time_val.replace(tzinfo=UTC)
        return time_val

    def _row_to_bar(self, row, idx: int, *, timeframe: Timeframe | None = None) -> Bar:
        """Convert a DataFrame row into a Bar.

        timeframe: if provided, used for the Bar.timeframe (multi-TF runs);
                   else falls back to self.timeframe (single-TF backwards compat).
        """
        time_val = self._parse_row_time(row)
        tf = timeframe if timeframe is not None else self.timeframe
        return Bar(
            symbol=self.instrument,
            timeframe=tf,
            open_time_utc=time_val,
            open=float(row.open),
            high=float(row.high),
            low=float(row.low),
            close=float(row.close),
            volume=float(getattr(row, "volume", 0.0)),
            source="replay",
        )

    def _process_pending_for_bar(
        self,
        handle: _ReplayAccountHandle,
        bar: Bar,
        idx: int,
    ) -> None:
        """MARKET fills next-bar-open + slippage. LIMIT fills exact at price.
        STOP triggers + next-bar fills MARKET-style.

        Mirrors paper-trader's _process_pending_for_bar logic at a high level
        (without DB persistence + bus publishing).
        """
        resolved: list[int] = []
        for ticket_id, po in handle._pending.items():
            if po.order.instrument != bar.symbol:
                continue
            if bar.open_time_utc <= po.queued_at:
                continue
            po.bars_seen_since_queue += 1
            filled = self._try_fill(handle, po, bar, idx)
            if filled:
                resolved.append(ticket_id)
                continue
            # Expiry
            ot = po.order.order_type
            is_triggered_stop = po.triggered_at_bar_time is not None and ot in (
                OrderType.BUY_STOP,
                OrderType.SELL_STOP,
            )
            if (
                po.order.expires_after_bars is not None
                and po.bars_seen_since_queue >= po.order.expires_after_bars
                and not is_triggered_stop
            ):
                resolved.append(ticket_id)
                handle._dispatch(
                    RejectedSignal(
                        ticket_id=ticket_id,
                        instrument=po.order.instrument,
                        reason="order_expired",
                        detail="",
                    )
                )
        for tid in resolved:
            handle._pending.pop(tid, None)

    def _try_fill(
        self,
        handle: _ReplayAccountHandle,
        po: _ReplayPending,
        bar: Bar,
        idx: int,
    ) -> bool:
        ot = po.order.order_type
        if ot == OrderType.MARKET:
            slip = self.costs.slippage_frac() * bar.open
            fill = bar.open + slip if po.order.direction == Direction.LONG else bar.open - slip
            self._make_open(
                handle, po, fill_price=fill, bar=bar, idx=idx, slippage_pips=self.costs.slippage_bps
            )
            return True
        if ot in (OrderType.BUY_LIMIT, OrderType.SELL_LIMIT):
            if po.order.limit_price is None:
                return False
            if po.order.direction == Direction.LONG and bar.low <= po.order.limit_price:
                self._make_open(
                    handle, po, fill_price=po.order.limit_price, bar=bar, idx=idx, slippage_pips=0.0
                )
                return True
            if po.order.direction == Direction.SHORT and bar.high >= po.order.limit_price:
                self._make_open(
                    handle, po, fill_price=po.order.limit_price, bar=bar, idx=idx, slippage_pips=0.0
                )
                return True
            return False
        if ot in (OrderType.BUY_STOP, OrderType.SELL_STOP):
            if po.order.stop_trigger_price is None:
                return False
            if po.triggered_at_bar_time is None:
                # Phase A
                if (
                    po.order.direction == Direction.LONG
                    and bar.high >= po.order.stop_trigger_price
                    or po.order.direction == Direction.SHORT
                    and bar.low <= po.order.stop_trigger_price
                ):
                    po.triggered_at_bar_time = bar.open_time_utc
                return False
            # Phase B
            if bar.open_time_utc > po.triggered_at_bar_time:
                slip = self.costs.slippage_frac() * bar.open
                fill = bar.open + slip if po.order.direction == Direction.LONG else bar.open - slip
                self._make_open(
                    handle,
                    po,
                    fill_price=fill,
                    bar=bar,
                    idx=idx,
                    slippage_pips=self.costs.slippage_bps,
                )
                return True
        return False

    def _make_open(
        self,
        handle: _ReplayAccountHandle,
        po: _ReplayPending,
        *,
        fill_price: float,
        bar: Bar,
        idx: int,
        slippage_pips: float,
    ) -> None:
        direction_str = (
            po.order.direction.value if hasattr(po.order.direction, "value") else po.order.direction
        )
        trade_id = f"replay_{uuid.uuid4().hex[:8]}"
        pos = _ReplayOpen(
            ticket_id=po.ticket_id,
            trade_id=trade_id,
            instrument=po.order.instrument,
            direction=direction_str,
            lots=po.order.lots,
            original_lots=po.order.lots,
            entry_price=fill_price,
            stop_price=po.order.stop_price,
            target_price=po.order.target_price,
            entry_time=bar.open_time_utc,
            entry_bar_idx=idx,
            max_bars_in_trade=po.order.max_bars_in_trade,
            risk_per_unit=abs(fill_price - po.order.stop_price),
        )
        handle._open[po.ticket_id] = pos
        # Compute risk_at_entry_usd for FillEvent (informational)
        stop_dist = abs(fill_price - po.order.stop_price)
        risk_usd = stop_dist * po.order.lots * 100_000.0  # rough notional approx
        target_dist = abs(po.order.target_price - fill_price)
        target_usd = target_dist * po.order.lots * 100_000.0
        rr = target_usd / risk_usd if risk_usd > 0 else 0.0
        handle._dispatch(
            FillEvent(
                ticket_id=po.ticket_id,
                trade_id=trade_id,
                instrument=po.order.instrument,
                direction=Direction(direction_str),
                lots=po.order.lots,
                fill_price=fill_price,
                fill_time=bar.open_time_utc,
                stop_price=po.order.stop_price,
                target_price=po.order.target_price,
                risk_at_entry_usd=risk_usd,
                target_at_entry_usd=target_usd,
                rr_at_entry=rr,
                commission_usd=0.0,
                slippage_pips=slippage_pips,
            )
        )

    def _check_exits_for_bar(
        self,
        handle: _ReplayAccountHandle,
        bar: Bar,
        idx: int,
    ) -> None:
        """SL/TP intra-bar + time-stop."""
        for ticket_id in list(handle._open.keys()):
            pos = handle._open.get(ticket_id)
            if pos is None or pos.instrument != bar.symbol:
                continue
            # Don't check exits on the entry bar itself
            if idx == pos.entry_bar_idx:
                continue
            # ---- Partial-TP FIRST (mirrors research _check_exit ordering) ----
            # Fills the fraction at the EXACT partial_tp_price (limit), then moves
            # SL to BE. Checked before SL/TP so a bar touching both partial + SL
            # books the partial (and BE-protects the remainder) like research.
            if pos.partial_tp_price is not None and not pos.partial_taken:
                ptp = pos.partial_tp_price
                touched = (pos.direction == "long" and bar.high >= ptp) or (
                    pos.direction == "short" and bar.low <= ptp
                )
                if touched:
                    handle._finalize_partial_close(
                        pos,
                        ptp,
                        "partial",
                        pos.partial_tp_fraction,
                    )
                    if pos.move_sl_to_be_after_partial:
                        pos.stop_price = pos.entry_price
                    pos.partial_taken = True
            slip = self.costs.slippage_frac() * bar.open
            sl_hit = False
            tp_hit = False
            exit_price = bar.close
            if pos.direction == "long":
                if bar.low <= pos.stop_price:
                    sl_hit = True
                    exit_price = pos.stop_price - slip
                elif bar.high >= pos.target_price:
                    tp_hit = True
                    exit_price = pos.target_price - slip
            else:
                if bar.high >= pos.stop_price:
                    sl_hit = True
                    exit_price = pos.stop_price + slip
                elif bar.low <= pos.target_price:
                    tp_hit = True
                    exit_price = pos.target_price + slip
            if sl_hit:
                handle._finalize_full_close(pos, exit_price, "sl")
                continue
            if tp_hit:
                handle._finalize_full_close(pos, exit_price, "tp")
                continue
            # Time stop
            pos.bars_seen_since_fill += 1
            if (
                pos.max_bars_in_trade is not None
                and pos.bars_seen_since_fill >= pos.max_bars_in_trade
            ):
                exit_price = bar.close - slip if pos.direction == "long" else bar.close + slip
                handle._finalize_full_close(pos, exit_price, "time_stop")

    def _record_trade(self, **kwargs) -> None:
        self._trades.append(_TradeRecord(**kwargs))


# ---------- CLI ----------


def _load_strategy_from_template(template_path: Path) -> StrategyBase:
    """Load and instantiate the strategy class from `<template>/strategy.py`."""
    py = template_path / "strategy.py"
    if not py.is_file():
        raise FileNotFoundError(f"strategy.py missing: {py}")
    spec = importlib.util.spec_from_file_location(f"_replay_{template_path.name}", py)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {py}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    for attr in vars(mod).values():
        if isinstance(attr, type) and issubclass(attr, StrategyBase) and attr is not StrategyBase:
            return attr(instance_path=template_path)
    raise RuntimeError(f"no StrategyBase subclass in {py}")


def _load_bars_csv(csv_path: Path) -> pd.DataFrame:
    """Load OHLCV CSV. Expects columns: time/open_time_utc, open, high, low, close, volume."""
    df = pd.read_csv(csv_path)
    if "open_time_utc" in df.columns:
        df["open_time_utc"] = pd.to_datetime(df["open_time_utc"], utc=True)
    elif "time" in df.columns:
        df["time"] = pd.to_datetime(df["time"], utc=True)
    return df


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scripts.replay_strategy",
        description="Replay a desk-platform strategy template against historical bars.",
    )
    parser.add_argument(
        "--template",
        type=Path,
        required=True,
        help="Path to strategy template dir (contains strategy.py).",
    )
    parser.add_argument("--bars", type=Path, help="(Single-TF mode) Path to OHLCV CSV.")
    parser.add_argument("--bars-m5", type=Path, help="(Multi-TF) M5 OHLCV CSV.")
    parser.add_argument("--bars-h1", type=Path, help="(Multi-TF) H1 OHLCV CSV.")
    parser.add_argument("--bars-h4", type=Path, help="(Multi-TF) H4 OHLCV CSV.")
    parser.add_argument("--bars-d1", type=Path, help="(Multi-TF) D1 OHLCV CSV.")
    parser.add_argument(
        "--primary-tf",
        type=str,
        default=None,
        help="(Multi-TF) which TF drives SL/TP/fills (default: M5).",
    )
    parser.add_argument("--out", type=Path, required=True, help="Output trades CSV path.")
    parser.add_argument("--cost-bps", type=float, default=10.0)
    parser.add_argument("--slippage-bps", type=float, default=2.0)
    parser.add_argument("--instrument", type=str, default="SOLUSD")
    parser.add_argument(
        "--timeframe",
        type=str,
        default="M5",
        help="(Single-TF) bar timeframe (M1/M5/M15/H1/H4/D1).",
    )
    parser.add_argument(
        "--is-oos-split-idx", type=int, default=None, help="Bar index where IS/OOS split happens."
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    # Determine single-TF vs multi-TF mode based on which --bars-* are set.
    multi_tf_files: dict[Timeframe, Path] = {}
    if args.bars_m5:
        multi_tf_files[Timeframe.M5] = args.bars_m5
    if args.bars_h1:
        multi_tf_files[Timeframe.H1] = args.bars_h1
    if args.bars_h4:
        multi_tf_files[Timeframe.H4] = args.bars_h4
    if args.bars_d1:
        multi_tf_files[Timeframe.D1] = args.bars_d1

    if not multi_tf_files and not args.bars:
        print(
            "ERROR: must provide either --bars (single-TF) or --bars-m5/h1/h4 (multi-TF)",
            file=sys.stderr,
        )
        return 1

    strategy = _load_strategy_from_template(args.template)
    engine = ReplayEngine(
        costs=ReplayCosts(cost_bps=args.cost_bps, slippage_bps=args.slippage_bps),
        instrument=args.instrument,
        timeframe=Timeframe(args.timeframe),
    )

    if multi_tf_files:
        bars_by_tf: dict[Timeframe, pd.DataFrame] = {}
        for tf, p in multi_tf_files.items():
            df = _load_bars_csv(p)
            print(f"Loaded {tf.value}: {len(df):,} bars from {p.name}")
            bars_by_tf[tf] = df
        primary = Timeframe(args.primary_tf) if args.primary_tf else Timeframe.M5
        trades_df = engine.run_multi_tf(
            strategy,
            bars_by_tf,
            primary_tf=primary,
            is_oos_split_idx=args.is_oos_split_idx,
        )
    else:
        bars = _load_bars_csv(args.bars)
        print(f"Loaded {len(bars):,} bars from {args.bars.name}")
        trades_df = engine.run(strategy, bars, is_oos_split_idx=args.is_oos_split_idx)

    # Sidecar state dump for diagnostics (counters + final phase + position state).
    # Excludes the bar buffers to keep file readable; everything else round-trips.
    import json

    state_out_path = args.out.with_suffix(".state.json")
    state = strategy.get_state()
    # Drop the bulky bar buffers — diagnostics don't need them, and they
    # bloat the file by ~50KB+.
    for k in ("m5_bars", "h1_bars", "h4_bars"):
        state.pop(k, None)
    state_out_path.write_text(json.dumps(state, indent=2, default=str), encoding="utf-8")
    print(f"Strategy state dumped to {state_out_path}")
    trades_df.to_csv(args.out, index=False)

    if not trades_df.empty:
        total_r = float(trades_df["r_net"].sum())
        n = len(trades_df)
        wins = int((trades_df["r_net"] > 0).sum())
        wr = wins / n if n else 0.0
        avg_r = float(trades_df["r_net"].mean())
        print("\n=== Replay summary ===")
        print(f"Trades: {n}")
        print(f"Win rate: {wr * 100:.1f}%")
        print(f"Avg R: {avg_r:+.3f}")
        print(f"Total R: {total_r:+.2f}")
    else:
        print("No trades — strategy emitted no signals on this bar window.")

    print(f"\nWrote {args.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
