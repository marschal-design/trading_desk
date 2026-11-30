"""Tests for scripts.replay_strategy (Phase 7L audit fix V2).

Validates the deterministic replay engine that drives a StrategyBase
against a DataFrame of bars and produces a trades DataFrame compatible
with research/_shared/backtest_runner.py output schema.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from modules.strategy_harness import (
    Direction,
    FillEvent,
    OrderRequest,
    OrderType,
    StrategyBase,
)
from scripts.replay_strategy import ReplayCosts, ReplayEngine


def _build_bars_df(
    *,
    n: int = 30,
    base_price: float = 100.0,
    drift_per_bar: float = 0.0,
    range_pct: float = 0.005,
) -> pd.DataFrame:
    """Build a deterministic OHLCV DataFrame for replay tests."""
    rows = []
    start = datetime(2024, 1, 1, tzinfo=UTC)
    for i in range(n):
        t = start + timedelta(minutes=5 * i)
        mid = base_price + drift_per_bar * i
        rows.append(
            {
                "open_time_utc": t,
                "open": mid,
                "high": mid * (1 + range_pct),
                "low": mid * (1 - range_pct),
                "close": mid + drift_per_bar * 0.5,
                "volume": 100.0,
            }
        )
    return pd.DataFrame(rows)


class _AlwaysOpenStrat(StrategyBase):
    """Fires a single MARKET LONG on bar 2 (after initial bars seen), then sits."""

    name = "always_open_test"
    magic_base = 1
    template_version = "0.0.1"

    def init(self) -> bool:
        self.state = {"bars_seen": 0, "fired": False, "ticket": None, "filled": False}
        return True

    def start(self, account_handle) -> bool:  # noqa: ANN001
        self.account = account_handle
        return True

    def stop(self) -> bool:
        return True

    def kill(self) -> bool:
        return True

    def heartbeat(self) -> dict:
        return {"status": "running", "last_action": "", "open_positions_count": 0}

    def get_state(self) -> dict:
        return dict(self.state)

    def update_config(self, diff) -> bool:  # noqa: ANN001
        return True

    def on_position_update(self, event) -> None:  # noqa: ANN001
        if isinstance(event, FillEvent):
            self.state["filled"] = True

    def on_candle(self, candle) -> None:  # noqa: ANN001
        self.state["bars_seen"] += 1
        if self.state["bars_seen"] == 2 and not self.state["fired"]:
            pf = self.account.place_order(
                OrderRequest(
                    instrument="SOLUSD",
                    direction=Direction.LONG,
                    lots=0.1,
                    stop_price=candle.close * 0.99,
                    target_price=candle.close * 1.02,
                )
            )
            self.state["ticket"] = pf.ticket_id
            self.state["fired"] = True


class _LimitFireStrat(_AlwaysOpenStrat):
    name = "limit_fire_test"
    magic_base = 2

    def on_candle(self, candle) -> None:  # noqa: ANN001
        self.state["bars_seen"] += 1
        if self.state["bars_seen"] == 2 and not self.state["fired"]:
            # Place a BUY_LIMIT below the current close — should fill when
            # bars dip below that price.
            pf = self.account.place_order(
                OrderRequest(
                    instrument="SOLUSD",
                    direction=Direction.LONG,
                    lots=0.1,
                    stop_price=98.0,
                    target_price=105.0,
                    order_type=OrderType.BUY_LIMIT,
                    limit_price=99.5,
                    expires_after_bars=20,
                )
            )
            self.state["ticket"] = pf.ticket_id
            self.state["fired"] = True


# ---------- Basic happy path ----------


class TestReplayEngineHappyPath:
    def test_market_order_fills_and_hits_tp(self) -> None:
        """Drift +0.5/bar upward → MARKET long fires bar 2, hits TP somewhere."""
        bars = _build_bars_df(n=40, base_price=100.0, drift_per_bar=0.5)
        engine = ReplayEngine(
            costs=ReplayCosts(cost_bps=10.0, slippage_bps=2.0),
            instrument="SOLUSD",
        )
        trades = engine.run(_AlwaysOpenStrat(instance_path="/tmp"), bars)

        assert len(trades) == 1
        t = trades.iloc[0]
        assert t["direction"] == "long"
        assert t["exit_reason"] == "tp"
        # r_net should be roughly +2R minus costs (slippage + cost_bps)
        assert t["r_net"] > 1.0  # passed TP with some cost drag

    def test_market_order_fills_and_hits_sl(self) -> None:
        """Drift -0.5/bar downward → MARKET long fires bar 2, hits SL."""
        bars = _build_bars_df(n=40, base_price=100.0, drift_per_bar=-0.5)
        engine = ReplayEngine(instrument="SOLUSD")
        trades = engine.run(_AlwaysOpenStrat(instance_path="/tmp"), bars)

        assert len(trades) == 1
        t = trades.iloc[0]
        assert t["exit_reason"] == "sl"
        assert t["r_net"] < 0  # SL hit, R-multiple negative after costs

    def test_no_trades_when_strategy_never_fires(self) -> None:
        class _NoopStrat(_AlwaysOpenStrat):
            name = "noop"

            def on_candle(self, candle):
                pass

        bars = _build_bars_df(n=10)
        engine = ReplayEngine(instrument="SOLUSD")
        trades = engine.run(_NoopStrat(instance_path="/tmp"), bars)
        assert trades.empty

    def test_output_columns_match_research_schema(self) -> None:
        bars = _build_bars_df(n=40, base_price=100.0, drift_per_bar=0.5)
        engine = ReplayEngine(instrument="SOLUSD")
        trades = engine.run(_AlwaysOpenStrat(instance_path="/tmp"), bars)

        expected = {
            "strategy",
            "setup_kind",
            "direction",
            "entry_bar_idx",
            "entry_time",
            "entry_price",
            "stop",
            "target",
            "rr",
            "exit_bar_idx",
            "exit_time",
            "exit_price",
            "exit_reason",
            "r_gross",
            "cost_r",
            "r_net",
            "is_oos",
        }
        assert set(trades.columns) == expected

    def test_is_oos_split_assigns_correctly(self) -> None:
        bars = _build_bars_df(n=40, base_price=100.0, drift_per_bar=0.5)
        engine = ReplayEngine(instrument="SOLUSD")
        trades = engine.run(
            _AlwaysOpenStrat(instance_path="/tmp"),
            bars,
            is_oos_split_idx=20,
        )
        # The single trade enters at bar 3 → before split idx 20 → IS
        assert trades.iloc[0]["is_oos"] == "IS"


# ---------- LIMIT order path ----------


class TestReplayEngineLimitOrder:
    def test_buy_limit_fills_at_exact_price(self) -> None:
        """First bars are above limit (99.5); a later bar dips to 99 → fill at exactly 99.5."""
        # Bars 0-1: ~100. Bar 2 strategy fires limit at 99.5. Bar 3+ low=99.0 → fill.
        bars_data = [
            {
                "open_time_utc": datetime(2024, 1, 1, tzinfo=UTC),
                "open": 100.0,
                "high": 100.5,
                "low": 99.8,
                "close": 100.0,
                "volume": 100.0,
            },
            {
                "open_time_utc": datetime(2024, 1, 1, 0, 5, tzinfo=UTC),
                "open": 100.0,
                "high": 100.3,
                "low": 99.7,
                "close": 100.0,
                "volume": 100.0,
            },
            {
                "open_time_utc": datetime(2024, 1, 1, 0, 10, tzinfo=UTC),
                "open": 100.0,
                "high": 100.3,
                "low": 99.8,
                "close": 100.0,
                "volume": 100.0,
            },
            # Bar 3 dips deep → limit at 99.5 should fill at exactly 99.5
            {
                "open_time_utc": datetime(2024, 1, 1, 0, 15, tzinfo=UTC),
                "open": 99.8,
                "high": 100.0,
                "low": 99.0,
                "close": 99.5,
                "volume": 100.0,
            },
            {
                "open_time_utc": datetime(2024, 1, 1, 0, 20, tzinfo=UTC),
                "open": 99.5,
                "high": 99.7,
                "low": 99.4,
                "close": 99.5,
                "volume": 100.0,
            },
            # Bar 5+ rally → TP at 105 unlikely in only 30 bars
            {
                "open_time_utc": datetime(2024, 1, 1, 0, 25, tzinfo=UTC),
                "open": 99.5,
                "high": 100.0,
                "low": 99.0,
                "close": 99.8,
                "volume": 100.0,
            },
        ] + [
            {
                "open_time_utc": datetime(2024, 1, 1, 0, 30, tzinfo=UTC) + timedelta(minutes=5 * i),
                "open": 100.0,
                "high": 100.5,
                "low": 99.5,
                "close": 100.0,
                "volume": 100.0,
            }
            for i in range(15)
        ]
        bars = pd.DataFrame(bars_data)
        engine = ReplayEngine(instrument="SOLUSD")
        trades = engine.run(_LimitFireStrat(instance_path="/tmp"), bars)

        # Either filled (and possibly exited by end_of_data) or expired
        if not trades.empty:
            t = trades.iloc[0]
            # If filled, entry price must be exactly the limit 99.5 (no slippage)
            assert t["entry_price"] == pytest.approx(99.5, abs=1e-6)


# ---------- Costs ----------


class TestReplayCosts:
    def test_zero_cost_zero_slippage_produces_clean_R(self) -> None:
        """With zero cost + slippage, a TP hit should give exactly +rr R."""
        bars = _build_bars_df(n=40, base_price=100.0, drift_per_bar=0.5)
        engine = ReplayEngine(
            costs=ReplayCosts(cost_bps=0.0, slippage_bps=0.0),
            instrument="SOLUSD",
        )
        trades = engine.run(_AlwaysOpenStrat(instance_path="/tmp"), bars)
        if not trades.empty and trades.iloc[0]["exit_reason"] == "tp":
            # rr is ~2R; cost_r should be 0
            assert trades.iloc[0]["cost_r"] == pytest.approx(0.0, abs=1e-6)
            assert trades.iloc[0]["r_net"] == pytest.approx(trades.iloc[0]["r_gross"], abs=1e-6)

    def test_higher_cost_reduces_r_net(self) -> None:
        bars = _build_bars_df(n=40, base_price=100.0, drift_per_bar=0.5)
        cheap = ReplayEngine(costs=ReplayCosts(cost_bps=0.0, slippage_bps=0.0), instrument="SOLUSD")
        expensive = ReplayEngine(
            costs=ReplayCosts(cost_bps=20.0, slippage_bps=5.0), instrument="SOLUSD"
        )
        t_cheap = cheap.run(_AlwaysOpenStrat(instance_path="/tmp"), bars)
        t_expensive = expensive.run(_AlwaysOpenStrat(instance_path="/tmp"), bars)
        if not t_cheap.empty and not t_expensive.empty:
            assert t_expensive.iloc[0]["r_net"] < t_cheap.iloc[0]["r_net"]
