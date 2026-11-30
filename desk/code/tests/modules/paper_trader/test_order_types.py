"""PaperTraderWinglet pending limit/stop order tests (Phase 7h.3).

Drives the winglet's handlers directly — no bus server — so tests focus on
the fill-engine queue logic. Setup:
  1. Build winglet with prod-style engines + cost model
  2. Register instance via _handle_spawn_completed
  3. Submit signals via _handle_signal with order_type/limit_price/etc.
  4. Drive bars via _handle_candle
  5. Inspect inst state + captured _enqueue_publish calls

Covers per-type fill rules, no-look-ahead, expiry sweep, cancel/modify
request handling, and order_modified event publish.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from db.models import Account, Strategy
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from tests.helpers.db import make_prod_engines

REPO_ROOT = Path(__file__).resolve().parents[5]
DESK_ROOT = REPO_ROOT / "desk"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"


@pytest.fixture
def env(tmp_path: Path):
    engines = make_prod_engines(tmp_path)
    with Session(engines.platform) as s:
        s.add(
            Strategy(
                strategy_id="dummy",
                name="dummy",
                magic_base=9999,
                template_path="/tmp/dummy",
                template_version="0.2.0",
                interface_version=2,
                status="ready",
            )
        )
        s.add(
            Account(
                account_id="paper_demo1",
                broker="paper",
                account_type="paper",
                daily_dd_budget_pct=5.0,
            )
        )
        s.commit()
    costs = load_default_costs(DEFAULT_COSTS_PATH)
    yield engines, costs
    engines.dispose_all()


@pytest.fixture
def winglet_with_instance(env) -> Iterator[tuple[PaperTraderWinglet, list[tuple[str, dict]]]]:
    """Returns (winglet, captured_publishes). Instance pre-registered."""
    engines, costs = env
    wg = PaperTraderWinglet(
        platform_engine=engines.platform,
        journals_engine=engines.journals,
        cost_model=costs,
    )
    captured: list[tuple[str, dict]] = []

    def _capture(topic: str, payload: dict) -> None:
        captured.append((topic, payload))

    # Patch publish to bypass bus
    wg._enqueue_publish = _capture  # type: ignore[method-assign]

    # Register instance directly
    wg._handle_spawn_completed(
        {
            "instance_id": "dummy.9999.paper_demo1.run1",
            "strategy_id": "dummy",
            "account_id": "paper_demo1",
            "run_tag": "run1",
            "auto_started": True,
        }
    )
    yield wg, captured


INSTANCE_ID = "dummy.9999.paper_demo1.run1"


def _bar_payload(
    *,
    symbol: str = "AUDUSD",
    minute: int,
    open_: float,
    high: float,
    low: float,
    close: float,
) -> dict:
    return {
        "symbol": symbol,
        "timeframe": "M1",
        "open_time_utc": datetime(2026, 5, 13, 9, minute, tzinfo=UTC).isoformat(),
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": 100.0,
        "source": "test",
    }


def _buy_limit_signal(
    *, ticket_id: int = 0, limit: float = 0.64500, expires: int | None = None
) -> dict:
    payload = {
        "instance_id": INSTANCE_ID,
        "strategy_id": "dummy",
        "ticket_id": ticket_id,
        "instrument": "AUDUSD",
        "direction": "long",
        "lots": 0.01,
        "stop_price": 0.64300,
        "target_price": 0.65100,
        "order_type": "buy_limit",
        "limit_price": limit,
    }
    if expires is not None:
        payload["expires_after_bars"] = expires
    return payload


def _sell_limit_signal(*, limit: float = 0.65500, expires: int | None = None) -> dict:
    payload = {
        "instance_id": INSTANCE_ID,
        "strategy_id": "dummy",
        "instrument": "AUDUSD",
        "direction": "short",
        "lots": 0.01,
        "stop_price": 0.65700,
        "target_price": 0.64900,
        "order_type": "sell_limit",
        "limit_price": limit,
    }
    if expires is not None:
        payload["expires_after_bars"] = expires
    return payload


def _buy_stop_signal(*, trigger: float = 0.65300, expires: int | None = None) -> dict:
    payload = {
        "instance_id": INSTANCE_ID,
        "strategy_id": "dummy",
        "instrument": "AUDUSD",
        "direction": "long",
        "lots": 0.01,
        "stop_price": 0.65100,
        "target_price": 0.65900,
        "order_type": "buy_stop",
        "stop_trigger_price": trigger,
    }
    if expires is not None:
        payload["expires_after_bars"] = expires
    return payload


def _sell_stop_signal(*, trigger: float = 0.64700) -> dict:
    return {
        "instance_id": INSTANCE_ID,
        "strategy_id": "dummy",
        "instrument": "AUDUSD",
        "direction": "short",
        "lots": 0.01,
        "stop_price": 0.64900,
        "target_price": 0.64100,
        "order_type": "sell_stop",
        "stop_trigger_price": trigger,
    }


# ---------- BUY_LIMIT ----------


class TestBuyLimit:
    def test_fills_at_exact_limit_when_bar_touches(self, winglet_with_instance) -> None:
        wg, captured = winglet_with_instance
        # Bar 0 establishes "now"
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(_buy_limit_signal(limit=0.64500))

        # Bar 1: price drops to 0.64400 → touches limit at 0.64500
        wg._handle_candle(
            _bar_payload(minute=1, open_=0.64800, high=0.64850, low=0.64400, close=0.64600)
        )

        fills = [p for t, p in captured if t.startswith("strategy.trade_opened.")]
        assert len(fills) == 1
        assert fills[0]["fill_price"] == 0.64500  # exact, no slippage
        assert fills[0]["slippage_pips"] == 0.0

    def test_no_fill_when_bar_does_not_touch(self, winglet_with_instance) -> None:
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(_buy_limit_signal(limit=0.64000))

        # Bar low only reaches 0.64600 — limit at 0.64000 not touched
        wg._handle_candle(
            _bar_payload(minute=1, open_=0.64900, high=0.64950, low=0.64600, close=0.64700)
        )

        fills = [p for t, p in captured if t.startswith("strategy.trade_opened.")]
        assert fills == []
        # Order still pending in queue
        inst = wg.get_instance_state(INSTANCE_ID)
        assert any(po.order_type == "buy_limit" for po in inst.pending_orders)

    def test_does_not_fill_on_same_bar_as_queue(self, winglet_with_instance) -> None:
        """No-look-ahead: signal queued at bar 0 close cannot fill on bar 0."""
        wg, captured = winglet_with_instance
        # Build a bar where price already touches the limit, then queue
        # the order AT this bar — must NOT fill until a later bar.
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64400, close=0.64600)
        )
        wg._handle_signal(_buy_limit_signal(limit=0.64500))

        fills = [p for t, p in captured if t.startswith("strategy.trade_opened.")]
        assert fills == []


# ---------- SELL_LIMIT ----------


class TestSellLimit:
    def test_fills_at_exact_limit_when_bar_touches(self, winglet_with_instance) -> None:
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(_sell_limit_signal(limit=0.65500))

        # Bar 1: price rises to 0.65600 → touches limit at 0.65500
        wg._handle_candle(
            _bar_payload(minute=1, open_=0.65200, high=0.65600, low=0.65150, close=0.65400)
        )

        fills = [p for t, p in captured if t.startswith("strategy.trade_opened.")]
        assert len(fills) == 1
        assert fills[0]["fill_price"] == 0.65500
        assert fills[0]["direction"] == "short"


# ---------- BUY_STOP ----------


class TestBuyStop:
    def test_triggers_on_one_bar_fills_on_next(self, winglet_with_instance) -> None:
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(_buy_stop_signal(trigger=0.65300))

        # Bar 1: high reaches 0.65350 → triggered, but no fill on this bar
        wg._handle_candle(
            _bar_payload(minute=1, open_=0.65100, high=0.65350, low=0.65080, close=0.65200)
        )
        fills_after_bar1 = [p for t, p in captured if t.startswith("strategy.trade_opened.")]
        assert fills_after_bar1 == []
        # State: triggered
        inst = wg.get_instance_state(INSTANCE_ID)
        po = next(p for p in inst.pending_orders if p.order_type == "buy_stop")
        assert po.triggered_at_bar_time is not None

        # Bar 2: fills at this bar's open + slippage
        wg._handle_candle(
            _bar_payload(minute=2, open_=0.65400, high=0.65450, low=0.65380, close=0.65420)
        )
        fills_after_bar2 = [p for t, p in captured if t.startswith("strategy.trade_opened.")]
        assert len(fills_after_bar2) == 1
        # Fill should be at bar.open ± slippage (existing _fill_pending path).
        # We don't assert exact slippage value, just that it landed near bar.open.
        fp = fills_after_bar2[0]["fill_price"]
        assert 0.65380 <= fp <= 0.65420

    def test_no_trigger_when_bar_does_not_reach(self, winglet_with_instance) -> None:
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(_buy_stop_signal(trigger=0.66000))

        wg._handle_candle(
            _bar_payload(minute=1, open_=0.65100, high=0.65200, low=0.65080, close=0.65180)
        )

        inst = wg.get_instance_state(INSTANCE_ID)
        po = next(p for p in inst.pending_orders if p.order_type == "buy_stop")
        assert po.triggered_at_bar_time is None


class TestSellStop:
    def test_triggers_low_then_fills_next_bar(self, winglet_with_instance) -> None:
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(_sell_stop_signal(trigger=0.64700))

        # Bar 1: low reaches 0.64680 → triggered
        wg._handle_candle(
            _bar_payload(minute=1, open_=0.64900, high=0.64950, low=0.64680, close=0.64800)
        )
        # Bar 2: fills
        wg._handle_candle(
            _bar_payload(minute=2, open_=0.64600, high=0.64650, low=0.64580, close=0.64620)
        )

        fills = [p for t, p in captured if t.startswith("strategy.trade_opened.")]
        assert len(fills) == 1
        assert fills[0]["direction"] == "short"


# ---------- Expiry ----------


class TestExpiry:
    def test_buy_limit_expires_after_n_bars(self, winglet_with_instance) -> None:
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        # expires_after_bars=3 — 3 bars without touching limit → cancel
        wg._handle_signal(_buy_limit_signal(limit=0.50000, expires=3))

        # 3 bars where price never reaches 0.50
        wg._handle_candle(
            _bar_payload(minute=1, open_=0.64900, high=0.64950, low=0.64850, close=0.64880)
        )
        wg._handle_candle(
            _bar_payload(minute=2, open_=0.64850, high=0.64900, low=0.64800, close=0.64830)
        )
        wg._handle_candle(
            _bar_payload(minute=3, open_=0.64830, high=0.64880, low=0.64780, close=0.64820)
        )

        rejections = [p for t, p in captured if t.startswith("strategy.trade_rejected.")]
        assert len(rejections) == 1
        assert rejections[0]["reason"] == "order_expired"

        # Audit log emitted too
        audits = [
            p for t, p in captured if t == "logs.audit" and p["action_type"] == "ORDER_EXPIRED"
        ]
        assert len(audits) == 1

        # Order dropped from queue
        inst = wg.get_instance_state(INSTANCE_ID)
        assert inst.pending_orders == []

    def test_no_expiry_when_filled_in_time(self, winglet_with_instance) -> None:
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(_buy_limit_signal(limit=0.64800, expires=5))

        # Bar 1: fills immediately (low=0.64750 touches limit at 0.64800)
        wg._handle_candle(
            _bar_payload(minute=1, open_=0.64850, high=0.64900, low=0.64750, close=0.64820)
        )

        rejections = [p for t, p in captured if t.startswith("strategy.trade_rejected.")]
        assert rejections == []
        fills = [p for t, p in captured if t.startswith("strategy.trade_opened.")]
        assert len(fills) == 1

    def test_triggered_stop_with_expiry_one_does_not_expire_on_trigger_bar(
        self,
        winglet_with_instance,
    ) -> None:
        """Audit fix S1: a STOP order with expires_after_bars=1 must NOT
        expire on the trigger bar — Phase B fill happens on the NEXT bar
        and the order is mid-execution, not "still pending"."""
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(
            {
                "instance_id": INSTANCE_ID,
                "strategy_id": "dummy",
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.65100,
                "target_price": 0.65900,
                "order_type": "buy_stop",
                "stop_trigger_price": 0.65300,
                "expires_after_bars": 1,
            }
        )

        # Bar 1: triggers AND bars_seen_since_queue=1 == expires_after_bars=1.
        # Pre-fix this would have expired the order. Post-fix it survives
        # to Phase B on bar 2.
        wg._handle_candle(
            _bar_payload(minute=1, open_=0.65100, high=0.65350, low=0.65080, close=0.65200)
        )

        rejections = [p for t, p in captured if t.startswith("strategy.trade_rejected.")]
        assert rejections == [], f"unexpected rejection: {rejections}"
        # Order still pending (now in triggered state) for the next bar
        inst = wg.get_instance_state(INSTANCE_ID)
        assert len(inst.pending_orders) == 1
        assert inst.pending_orders[0].triggered_at_bar_time is not None

        # Bar 2: Phase B fill
        wg._handle_candle(
            _bar_payload(minute=2, open_=0.65400, high=0.65450, low=0.65380, close=0.65420)
        )
        fills = [p for t, p in captured if t.startswith("strategy.trade_opened.")]
        assert len(fills) == 1


# ---------- cancel_order_request ----------


class TestCancelOrderRequest:
    def test_cancels_pending_and_emits_rejection(self, winglet_with_instance) -> None:
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(_buy_limit_signal(limit=0.64500))

        inst = wg.get_instance_state(INSTANCE_ID)
        ticket = inst.pending_orders[0].ticket_id

        wg._handle_cancel_order_request(
            {
                "instance_id": INSTANCE_ID,
                "ticket": ticket,
                "reason": "strategy_aborted",
            }
        )

        # Pending order dropped
        assert inst.pending_orders == []
        # Rejection emitted
        rejections = [p for t, p in captured if t.startswith("strategy.trade_rejected.")]
        assert len(rejections) == 1
        assert rejections[0]["reason"] == "cancelled_by_strategy"
        assert rejections[0]["ticket_id"] == ticket
        # Audit row emitted
        audits = [
            p
            for t, p in captured
            if t == "logs.audit" and p["action_type"] == "ORDER_CANCELLED_BY_STRATEGY"
        ]
        assert len(audits) == 1

    def test_unknown_ticket_silent(self, winglet_with_instance) -> None:
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )

        wg._handle_cancel_order_request({"instance_id": INSTANCE_ID, "ticket": 99999, "reason": ""})
        rejections = [p for t, p in captured if t.startswith("strategy.trade_rejected.")]
        assert rejections == []


# ---------- modify_order_request ----------


class TestModifyOrderRequest:
    def test_modify_limit_price_publishes_order_modified(self, winglet_with_instance) -> None:
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(_buy_limit_signal(limit=0.64500))

        inst = wg.get_instance_state(INSTANCE_ID)
        ticket = inst.pending_orders[0].ticket_id

        wg._handle_modify_order_request(
            {
                "instance_id": INSTANCE_ID,
                "ticket": ticket,
                "limit_price": 0.64400,
                "reason": "rebracket",
            }
        )

        # Cache mutated
        po = inst.pending_orders[0]
        assert po.limit_price == 0.64400

        # order_modified published
        modifies = [p for t, p in captured if t.startswith("strategy.order_modified.")]
        assert len(modifies) == 1
        assert modifies[0]["new_limit_price"] == 0.64400
        assert modifies[0]["new_stop_trigger_price"] is None
        assert modifies[0]["reason"] == "rebracket"

        # Audit row emitted
        audits = [
            p for t, p in captured if t == "logs.audit" and p["action_type"] == "ORDER_MODIFIED"
        ]
        assert len(audits) == 1
        assert "limit_price" in audits[0]["context_json"]["modified_fields"]

    def test_modify_stop_resets_triggered_state(self, winglet_with_instance) -> None:
        """If a BUY_STOP already triggered, modifying its trigger should
        un-trigger it (the new trigger must be crossed again)."""
        wg, _ = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(_buy_stop_signal(trigger=0.65300))

        # Bar 1: triggers
        wg._handle_candle(
            _bar_payload(minute=1, open_=0.65100, high=0.65350, low=0.65080, close=0.65200)
        )
        inst = wg.get_instance_state(INSTANCE_ID)
        po = inst.pending_orders[0]
        assert po.triggered_at_bar_time is not None

        # Modify trigger up — should un-trigger
        wg._handle_modify_order_request(
            {
                "instance_id": INSTANCE_ID,
                "ticket": po.ticket_id,
                "stop_trigger_price": 0.65500,
            }
        )
        assert po.stop_trigger_price == 0.65500
        assert po.triggered_at_bar_time is None

    def test_modify_limit_with_stop_trigger_rejected(self, winglet_with_instance) -> None:
        """Defensive check at paper-trader — BusAccountHandle catches this
        upstream too, but paper-trader doesn't trust the request blindly."""
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(_buy_limit_signal(limit=0.64500))

        inst = wg.get_instance_state(INSTANCE_ID)
        ticket = inst.pending_orders[0].ticket_id

        wg._handle_modify_order_request(
            {
                "instance_id": INSTANCE_ID,
                "ticket": ticket,
                "stop_trigger_price": 0.65200,
            }
        )

        # No mutation
        po = inst.pending_orders[0]
        assert po.limit_price == 0.64500
        assert po.stop_trigger_price is None
        # Rejection emitted
        rejections = [p for t, p in captured if t.startswith("strategy.trade_rejected.")]
        assert len(rejections) == 1
        assert rejections[0]["reason"] == "invalid_modify"

    def test_modify_stop_with_limit_price_rejected(self, winglet_with_instance) -> None:
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(_buy_stop_signal(trigger=0.65300))

        inst = wg.get_instance_state(INSTANCE_ID)
        ticket = inst.pending_orders[0].ticket_id

        wg._handle_modify_order_request(
            {
                "instance_id": INSTANCE_ID,
                "ticket": ticket,
                "limit_price": 0.65000,
            }
        )

        po = inst.pending_orders[0]
        assert po.stop_trigger_price == 0.65300
        assert po.limit_price is None
        rejections = [p for t, p in captured if t.startswith("strategy.trade_rejected.")]
        assert any(r["reason"] == "invalid_modify" for r in rejections)


# ---------- News cancel applies to limit/stop too ----------


class TestNewsCancelOnPendingLimit:
    def test_buy_limit_cancelled_by_news(self, winglet_with_instance) -> None:
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        wg._handle_signal(_buy_limit_signal(limit=0.64500))

        # USD news event
        wg._handle_news_event_imminent(
            {
                "event_id": "evt_test",
                "currencies": ["USD"],
                "event_name": "NFP",
                "impact": "high",
            }
        )

        rejections = [p for t, p in captured if t.startswith("strategy.trade_rejected.")]
        assert any(r["reason"] == "news_cancelled" for r in rejections)
        inst = wg.get_instance_state(INSTANCE_ID)
        assert inst.pending_orders == []


# ---------- MARKET backwards compat ----------


class TestMarketBackwardsCompat:
    def test_market_order_still_fills_next_bar_open(self, winglet_with_instance) -> None:
        """Smoke: existing MARKET path still works after refactor — fills at
        next bar's open + slippage as before, NO order_type required in payload."""
        wg, captured = winglet_with_instance
        wg._handle_candle(
            _bar_payload(minute=0, open_=0.65000, high=0.65050, low=0.64950, close=0.65000)
        )
        # Legacy payload — no order_type field
        wg._handle_signal(
            {
                "instance_id": INSTANCE_ID,
                "strategy_id": "dummy",
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.64800,
                "target_price": 0.65300,
            }
        )

        wg._handle_candle(
            _bar_payload(minute=1, open_=0.65020, high=0.65080, low=0.65000, close=0.65050)
        )

        fills = [p for t, p in captured if t.startswith("strategy.trade_opened.")]
        assert len(fills) == 1
        # Fill near bar.open=0.65020 ± slippage
        assert 0.64990 <= fills[0]["fill_price"] <= 0.65050
