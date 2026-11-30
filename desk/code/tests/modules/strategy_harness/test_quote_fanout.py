"""OrchestratorWinglet quote fan-out tests (Phase 7d).

Verifies that quote.<instrument> events received on the bus are fanned out
to every registered BusAccountHandle's _latest_quotes cache via _apply_quote.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from modules.strategy_harness.bus_account_handle import BusAccountHandle
from modules.strategy_harness.winglet import OrchestratorWinglet


def _make_handle(account_id: str, instance_id: str) -> BusAccountHandle:
    """Build a minimal BusAccountHandle that doesn't need a real bus."""
    return BusAccountHandle(
        account_id=account_id,
        instance_id=instance_id,
        strategy_id="dummy",
        publish_signal=lambda topic, payload: None,
        on_rejected_sync=lambda r: None,
        gate_check=None,
        account_type="paper",
    )


def _quote_payload(
    *, instrument: str = "AUDUSD", bid: float = 0.65000, ask: float = 0.65010
) -> dict:
    return {
        "instrument": instrument,
        "bid": bid,
        "ask": ask,
        "spread": ask - bid,
        "spread_pips": (ask - bid) * 10000,
        "timestamp": datetime(2026, 5, 18, 10, 0, tzinfo=UTC).isoformat(),
        "source": "synth",
    }


@pytest.fixture
def wg_with_two_handles():
    """OrchestratorWinglet with two registered handles (different accounts)."""
    wg = OrchestratorWinglet(bus_url="ws://127.0.0.1:65535")
    h1 = _make_handle("acc1", "inst1")
    h2 = _make_handle("acc2", "inst2")
    wg._handles["inst1"] = h1
    wg._handles["inst2"] = h2
    return wg, h1, h2


class TestQuoteFanout:
    def test_quote_fanned_out_to_all_handles(self, wg_with_two_handles) -> None:
        wg, h1, h2 = wg_with_two_handles
        wg._handle_quote(_quote_payload(instrument="AUDUSD", bid=0.65000, ask=0.65010))

        assert "AUDUSD" in h1._latest_quotes
        assert "AUDUSD" in h2._latest_quotes
        assert h1._latest_quotes["AUDUSD"]["bid"] == 0.65000
        assert h2._latest_quotes["AUDUSD"]["ask"] == 0.65010

    def test_multi_instrument_quotes_cached_per_instrument(self, wg_with_two_handles) -> None:
        wg, h1, _ = wg_with_two_handles
        wg._handle_quote(_quote_payload(instrument="AUDUSD", bid=0.65000, ask=0.65010))
        wg._handle_quote(_quote_payload(instrument="XAUUSD", bid=2000.0, ask=2000.5))

        assert "AUDUSD" in h1._latest_quotes
        assert "XAUUSD" in h1._latest_quotes
        assert h1._latest_quotes["AUDUSD"]["bid"] == 0.65000
        assert h1._latest_quotes["XAUUSD"]["bid"] == 2000.0

    def test_last_write_wins(self, wg_with_two_handles) -> None:
        wg, h1, _ = wg_with_two_handles
        wg._handle_quote(_quote_payload(instrument="AUDUSD", bid=0.65000, ask=0.65010))
        wg._handle_quote(_quote_payload(instrument="AUDUSD", bid=0.65100, ask=0.65120))
        assert h1._latest_quotes["AUDUSD"]["bid"] == 0.65100

    def test_empty_payload_silently_dropped(self, wg_with_two_handles) -> None:
        wg, h1, _ = wg_with_two_handles
        wg._handle_quote({})  # must not raise
        assert h1._latest_quotes == {}

    def test_payload_without_instrument_dropped(self, wg_with_two_handles) -> None:
        wg, h1, _ = wg_with_two_handles
        wg._handle_quote({"bid": 0.65, "ask": 0.66})  # no instrument
        assert h1._latest_quotes == {}

    def test_handle_exception_does_not_break_fanout(self, wg_with_two_handles) -> None:
        """If one handle's _apply_quote raises, others still get the quote."""
        wg, h1, h2 = wg_with_two_handles

        # Sabotage h1
        def _boom(payload):
            raise RuntimeError("handle bug")

        h1._apply_quote = _boom

        wg._handle_quote(_quote_payload(instrument="AUDUSD", bid=0.65000, ask=0.65010))
        # h2 still got it
        assert "AUDUSD" in h2._latest_quotes
        assert h2._latest_quotes["AUDUSD"]["bid"] == 0.65000

    def test_no_handles_registered_is_noop(self) -> None:
        wg = OrchestratorWinglet(bus_url="ws://127.0.0.1:65535")
        wg._handle_quote(_quote_payload())  # must not raise
