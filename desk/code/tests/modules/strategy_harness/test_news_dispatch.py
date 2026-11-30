"""OrchestratorWinglet news_event_imminent → on_news_event dispatch tests (P1).

Companion to tests/modules/paper_trader/test_news_dispatch.py which verifies
the paper-trader's force-close + cancel-pending behavior. This file verifies
that OrchestratorWinglet correctly:
  1. Builds NewsEvent from payload
  2. Dispatches it to strategy.on_news_event via orchestrator.dispatch_news
  3. Only routes to instances trading affected instruments (currency substring)
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from modules.strategy_harness import StrategyBase
from modules.strategy_harness.account_handle import NewsEvent
from modules.strategy_harness.winglet import OrchestratorWinglet


class _SpyStrategy(StrategyBase):
    """Minimal strategy that records on_news_event calls."""

    name = "spy"
    magic_base = 1
    template_version = "1.0.0"

    def __init__(self, instance_path) -> None:  # noqa: ANN001
        super().__init__(instance_path)
        self.news_events_received: list[NewsEvent] = []

    def init(self) -> bool:
        self.state = {"news_count": 0}
        return True

    def start(self, account_handle) -> bool:  # noqa: ANN001
        self.account = account_handle
        return True

    def stop(self) -> bool:
        return True

    def kill(self) -> bool:
        return True

    def heartbeat(self) -> dict:
        return {}

    def get_state(self) -> dict:
        return dict(self.state)

    def update_config(self, diff: dict) -> bool:
        return True

    def on_position_update(self, event) -> None:  # noqa: ANN001
        pass

    def on_news_event(self, event: Any) -> None:
        if isinstance(event, NewsEvent):
            self.news_events_received.append(event)
            self.state["news_count"] += 1


def _make_payload(currencies: list[str], event_id: str = "evt_xyz") -> dict:
    """Build a news.event_imminent payload."""
    now = datetime.now(tz=UTC)
    return {
        "event_id": event_id,
        "event_name": "Test Rate Decision",
        "impact": "high",
        "currencies": currencies,
        "scheduled_at": (now + timedelta(minutes=70)).isoformat(),
        "restriction_window_start": now.isoformat(),
        "restriction_window_end": (now + timedelta(minutes=100)).isoformat(),
        "is_restricted": True,
    }


@pytest.fixture
def winglet_with_two_instances(tmp_path):
    """OrchestratorWinglet with two registered instances on different
    instruments (AUDUSD vs EURGBP) and an instance_subscription map.

    Bus is NOT connected — we call private handlers directly to test
    dispatch logic without spinning up a real BusServer.
    """
    wg = OrchestratorWinglet(bus_url="ws://127.0.0.1:65535")  # bogus URL
    # Manually register two instances (bypassing start_instance —
    # we don't need a real account_handle for this test)
    instances = {}
    for inst_id, instrument in [
        ("spy.1.acc1.r1", "AUDUSD"),
        ("spy.2.acc2.r1", "EURGBP"),
    ]:
        instance_path = tmp_path / inst_id
        instance_path.mkdir(parents=True)
        strategy = _SpyStrategy(instance_path)
        strategy.init()
        wg.orchestrator._instances[inst_id] = type(
            "MockLive",
            (),
            {"strategy": strategy, "instance_id": inst_id, "is_running": True},
        )()
        wg._set_subscriptions(inst_id, [instrument], ["M5"])
        instances[inst_id] = strategy
    return wg, instances


class TestNewsDispatch:
    def test_usd_event_dispatched_to_audusd_instance(self, winglet_with_two_instances) -> None:
        """USD news → AUDUSD instance gets NewsEvent, EURGBP doesn't."""
        wg, instances = winglet_with_two_instances
        wg._handle_news_event_imminent(_make_payload(["USD"]))

        audusd = instances["spy.1.acc1.r1"]
        eurgbp = instances["spy.2.acc2.r1"]
        assert len(audusd.news_events_received) == 1
        assert len(eurgbp.news_events_received) == 0

        event = audusd.news_events_received[0]
        assert event.event_id == "evt_xyz"
        assert event.event_name == "Test Rate Decision"
        assert event.impact == "high"
        assert "USD" in event.currencies
        assert event.is_restricted is True

    def test_eur_event_dispatched_to_eurgbp_instance(self, winglet_with_two_instances) -> None:
        """EUR news → EURGBP gets it (not AUDUSD)."""
        wg, instances = winglet_with_two_instances
        wg._handle_news_event_imminent(_make_payload(["EUR"]))

        assert len(instances["spy.1.acc1.r1"].news_events_received) == 0
        assert len(instances["spy.2.acc2.r1"].news_events_received) == 1

    def test_multi_currency_event_reaches_both(self, winglet_with_two_instances) -> None:
        """Event affecting USD + EUR reaches both instances."""
        wg, instances = winglet_with_two_instances
        wg._handle_news_event_imminent(_make_payload(["USD", "EUR"]))

        assert len(instances["spy.1.acc1.r1"].news_events_received) == 1
        assert len(instances["spy.2.acc2.r1"].news_events_received) == 1

    def test_empty_currencies_dropped(self, winglet_with_two_instances) -> None:
        """Payload with empty currencies → no dispatch."""
        wg, instances = winglet_with_two_instances
        wg._handle_news_event_imminent(_make_payload([]))
        assert len(instances["spy.1.acc1.r1"].news_events_received) == 0
        assert len(instances["spy.2.acc2.r1"].news_events_received) == 0

    def test_malformed_payload_handled_gracefully(self, winglet_with_two_instances) -> None:
        """Missing event_name → parser returns None → no dispatch (no crash)."""
        wg, instances = winglet_with_two_instances
        bad_payload = {"currencies": ["USD"]}  # missing required fields
        # Should NOT raise
        wg._handle_news_event_imminent(bad_payload)
        assert len(instances["spy.1.acc1.r1"].news_events_received) == 0

    def test_strategy_exception_does_not_crash_dispatch(self, winglet_with_two_instances) -> None:
        """If strategy.on_news_event raises, orchestrator logs + continues
        — does not propagate to caller. Tests Finding 4 robustness via
        orchestrator.dispatch_news's _safe_call wrapper.
        """
        wg, instances = winglet_with_two_instances

        # Make spy.1's on_news_event raise
        def _boom(event):
            raise RuntimeError("strategy bug")

        instances["spy.1.acc1.r1"].on_news_event = _boom
        # spy.2 should still receive the event
        wg._handle_news_event_imminent(_make_payload(["USD", "EUR"]))
        assert len(instances["spy.2.acc2.r1"].news_events_received) == 1
