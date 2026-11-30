"""Phase 7e P2 — spread gate tests for BusAccountHandle.

Verifies pre-publish spread check using cached quotes from quote-importer.
Three rejection paths: quote_stale (no quote or >5s old), spread_too_wide,
and accept (spread within tolerance).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from modules.strategy_harness import (
    BusAccountHandle,
    Direction,
    OrderRequest,
    RejectedSignal,
)


def _quote_payload(
    *,
    instrument: str = "AUDUSD",
    spread_pips: float = 1.0,
    age_seconds: float = 0.5,
) -> dict:
    bid = 0.65000
    ask = bid + spread_pips * 0.0001
    ts = datetime.now(tz=UTC) - timedelta(seconds=age_seconds)
    return {
        "instrument": instrument,
        "bid": bid,
        "ask": ask,
        "spread": spread_pips * 0.0001,
        "spread_pips": spread_pips,
        "timestamp": ts.isoformat(),
        "source": "synth",
    }


def _order(*, instrument: str = "AUDUSD", max_spread_pips: float | None = None) -> OrderRequest:
    return OrderRequest(
        instrument=instrument,
        direction=Direction.LONG,
        lots=0.01,
        stop_price=0.64900,
        target_price=0.65200,
        max_spread_pips=max_spread_pips,
    )


@pytest.fixture
def handle_factory():
    publishes: list[Any] = []
    rejections: list[RejectedSignal] = []

    def _build():
        return BusAccountHandle(
            account_id="paper_demo1",
            instance_id="dummy.9999.paper_demo1.run1",
            strategy_id="dummy",
            publish_signal=lambda topic, payload: publishes.append((topic, payload)),
            on_rejected_sync=rejections.append,
            gate_check=None,
            account_type="paper",
        )

    return _build, publishes, rejections


class TestSpreadGate:
    def test_no_max_spread_pips_skips_check(self, handle_factory) -> None:
        """Backwards compat: order without max_spread_pips ignores spread."""
        build, publishes, rejections = handle_factory
        h = build()
        # No quote cached, but order doesn't ask for spread check → should publish
        h.place_order(_order())  # max_spread_pips=None
        assert len(publishes) == 1
        assert len(rejections) == 0

    def test_spread_within_tolerance_publishes(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build()
        h._apply_quote(_quote_payload(spread_pips=1.0, age_seconds=0.1))
        h.place_order(_order(max_spread_pips=2.0))
        assert len(publishes) == 1
        assert len(rejections) == 0

    def test_spread_too_wide_rejects(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build()
        h._apply_quote(_quote_payload(spread_pips=5.0, age_seconds=0.1))
        h.place_order(_order(max_spread_pips=2.0))
        # Gate blocked the strategy.signal publish (audit still emits to logs.audit)
        signals = [p for t, p in publishes if t.startswith("strategy.signal")]
        assert len(signals) == 0
        assert len(rejections) == 1
        assert rejections[0].reason == "spread_too_wide"
        assert "5.00" in rejections[0].detail or "5.0" in rejections[0].detail

    def test_no_cached_quote_rejects_quote_stale(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build()
        # No quote cached
        h.place_order(_order(max_spread_pips=2.0))
        signals = [p for t, p in publishes if t.startswith("strategy.signal")]
        assert len(signals) == 0
        assert len(rejections) == 1
        assert rejections[0].reason == "quote_stale"
        assert "no cached quote" in rejections[0].detail

    def test_old_quote_rejects_quote_stale(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build()
        # Quote 10s old
        h._apply_quote(_quote_payload(spread_pips=1.0, age_seconds=10.0))
        h.place_order(_order(max_spread_pips=2.0))
        signals = [p for t, p in publishes if t.startswith("strategy.signal")]
        assert len(signals) == 0
        assert len(rejections) == 1
        assert rejections[0].reason == "quote_stale"
        assert "exceeds 5s" in rejections[0].detail

    def test_exactly_at_threshold_publishes(self, handle_factory) -> None:
        """Spread exactly at max_spread_pips — strict > comparison, allows."""
        build, publishes, rejections = handle_factory
        h = build()
        h._apply_quote(_quote_payload(spread_pips=2.0, age_seconds=0.1))
        h.place_order(_order(max_spread_pips=2.0))
        # 2.0 > 2.0 is False → allowed
        assert len(publishes) == 1
        assert len(rejections) == 0

    def test_different_instrument_quote_doesnt_help(self, handle_factory) -> None:
        """Quote for AUDUSD cached, but order is XAUUSD — should be quote_stale."""
        build, publishes, rejections = handle_factory
        h = build()
        h._apply_quote(_quote_payload(instrument="AUDUSD", spread_pips=1.0))
        h.place_order(_order(instrument="XAUUSD", max_spread_pips=2.0))
        signals = [p for t, p in publishes if t.startswith("strategy.signal")]
        assert len(signals) == 0
        assert len(rejections) == 1
        assert rejections[0].reason == "quote_stale"
        assert rejections[0].instrument == "XAUUSD"

    def test_malformed_quote_timestamp_rejects(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build()
        # Manually inject a malformed quote
        h._latest_quotes["AUDUSD"] = {
            "instrument": "AUDUSD",
            "spread_pips": 1.0,
            "timestamp": "not-a-date",
            "bid": 0.65,
            "ask": 0.6501,
        }
        h.place_order(_order(max_spread_pips=2.0))
        assert len(rejections) == 1
        assert rejections[0].reason == "quote_stale"

    def test_missing_spread_pips_field_rejects(self, handle_factory) -> None:
        """Phase 7e cleanup C: quote without spread_pips → quote_stale, not silent accept."""
        build, publishes, rejections = handle_factory
        h = build()
        h._latest_quotes["AUDUSD"] = {
            "instrument": "AUDUSD",
            "bid": 0.65,
            "ask": 0.6501,
            "timestamp": datetime.now(tz=UTC).isoformat(),
            # spread_pips intentionally missing
        }
        h.place_order(_order(max_spread_pips=2.0))
        signals = [p for t, p in publishes if t.startswith("strategy.signal")]
        assert len(signals) == 0
        assert len(rejections) == 1
        assert rejections[0].reason == "quote_stale"
        assert "missing spread_pips" in rejections[0].detail

    def test_non_numeric_spread_pips_rejects(self, handle_factory) -> None:
        """Phase 7e cleanup C: spread_pips not a number → quote_stale."""
        build, publishes, rejections = handle_factory
        h = build()
        h._latest_quotes["AUDUSD"] = {
            "instrument": "AUDUSD",
            "spread_pips": "not-a-number",
            "bid": 0.65,
            "ask": 0.6501,
            "timestamp": datetime.now(tz=UTC).isoformat(),
        }
        h.place_order(_order(max_spread_pips=2.0))
        assert len(rejections) == 1
        assert rejections[0].reason == "quote_stale"
        assert "not numeric" in rejections[0].detail


class TestSpreadGateAuditEmit:
    """Phase 7e cleanup B: logs.audit emit on spread rejection."""

    def test_spread_too_wide_emits_audit(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()
        h._apply_quote(_quote_payload(spread_pips=5.0, age_seconds=0.1))
        h.place_order(_order(max_spread_pips=2.0))
        # publishes captures audit emit (no strategy.signal because rejection)
        audit = [p for t, p in publishes if t == "logs.audit"]
        assert len(audit) == 1
        a = audit[0]
        assert a["action_type"] == "SPREAD_TOO_WIDE"
        assert a["actor"] == "bus-account-handle"
        assert a["target"] == "dummy.9999.paper_demo1.run1"
        assert a["context_json"]["reason"] == "spread_too_wide"
        assert a["context_json"]["max_spread_pips"] == 2.0
        assert a["context_json"]["spread_pips_observed"] == 5.0

    def test_quote_stale_emits_audit(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()
        # No quote cached → quote_stale
        h.place_order(_order(max_spread_pips=2.0))
        audit = [p for t, p in publishes if t == "logs.audit"]
        assert len(audit) == 1
        assert audit[0]["action_type"] == "QUOTE_STALE"
        assert audit[0]["context_json"]["reason"] == "quote_stale"

    def test_no_audit_when_no_max_spread_pips(self, handle_factory) -> None:
        """No spread check requested → no audit emit on this path."""
        build, publishes, _ = handle_factory
        h = build()
        h.place_order(_order())  # no max_spread_pips
        audit = [p for t, p in publishes if t == "logs.audit"]
        assert len(audit) == 0
