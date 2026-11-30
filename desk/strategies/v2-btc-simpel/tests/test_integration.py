"""Integration: candle feed + position-event flow (incl. gap_past_sl rejection)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from v2_strategy import V2BtcSimpel


def _started(tmp_path):
    from _helpers import MockAccountHandle
    s = V2BtcSimpel(instance_path=tmp_path)
    s.init()
    h = MockAccountHandle()
    s.start(h)
    return s, h


class TestCandleFeed:
    def test_flat_series_no_signal_no_crash(self, tmp_path: Path) -> None:
        from _helpers import make_flat_series
        s, h = _started(tmp_path)
        for bar in make_flat_series(n=120, timeframe="M15"):
            s.on_candle(bar)
        assert len(h.orders) == 0  # flat market -> no BOS -> no order
        assert s.state["candles_seen"]["M15"] == 120

    def test_daily_and_engine_advance(self, tmp_path: Path) -> None:
        from _helpers import make_bar, make_flat_series
        s, h = _started(tmp_path)
        s.on_candle(make_bar(open_time=datetime(2026, 1, 1, tzinfo=UTC), timeframe="D1",
                              open_p=100, high=105, low=95, close=102))
        for bar in make_flat_series(n=30, timeframe="M15"):
            s.on_candle(bar)
        assert s.state["candles_seen"]["D1"] == 1
        assert len(s._engine._c) == 30  # engine advanced every M15 bar

    def test_buffer_caps(self, tmp_path: Path) -> None:
        from _helpers import make_flat_series
        from v2_strategy import M15_BUFFER_BARS
        s, h = _started(tmp_path)
        for bar in make_flat_series(n=M15_BUFFER_BARS + 50, timeframe="M15"):
            s.on_candle(bar)
        assert len(s._c) == M15_BUFFER_BARS  # capped
        assert s._total_m15 == M15_BUFFER_BARS + 50  # absolute count preserved


class TestPositionEvents:
    def test_normal_fill_anchors_tp_and_enters(self, tmp_path: Path) -> None:
        from _helpers import make_fill_event
        s, h = _started(tmp_path)
        s.state["staged"] = {"direction": "long", "sl": 99.0, "rr": 2.0}
        s.state["pending"] = True
        s.state["pending_ticket"] = 1000
        s._on_fill(make_fill_event(ticket_id=1000, fill_price=100.0, stop_price=99.0))
        assert s.state["phase"] == "in_position"
        assert s.state["open_ticket"] == 1000
        # TP was anchored to fill via modify_position
        assert len(h.modifies) == 1
        assert h.modifies[0].target_price is not None and h.modifies[0].target_price > 100.0

    def test_gap_past_sl_rejected(self, tmp_path: Path) -> None:
        from _helpers import make_fill_event
        s, h = _started(tmp_path)
        # Long with SL ABOVE the fill -> research's setup_trade would return None.
        s.state["staged"] = {"direction": "long", "sl": 101.0, "rr": 2.0}
        s.state["pending"] = True
        s.state["pending_ticket"] = 1000
        s._on_fill(make_fill_event(ticket_id=1000, fill_price=100.0, stop_price=101.0))
        assert s.state["phase"] == "idle"
        assert s.state["open_ticket"] is None
        assert any(c.reason == "gap_past_sl" for c in h.closes)

    def test_close_returns_to_idle(self, tmp_path: Path) -> None:
        from _helpers import make_close_event, make_fill_event
        s, h = _started(tmp_path)
        s.state["staged"] = {"direction": "long", "sl": 99.0, "rr": 2.0}
        s.state["pending"] = True
        s._on_fill(make_fill_event(ticket_id=1000, fill_price=100.0, stop_price=99.0))
        s._on_close(make_close_event(ticket_id=1000, r_multiple=2.0))
        assert s.state["phase"] == "idle"
        assert s.state["open_ticket"] is None
        assert s.state["trades_total"] == 1
        assert s.state["wins"] == 1
