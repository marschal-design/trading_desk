"""Tests for OrderType + OrderRequest validation matrix (Phase 7h.1).

Covers all 5 order types × required/forbidden field combinations + the
direction ↔ order_type sanity checks. Backwards-compat (MARKET default)
is asserted both directly and via the broader test suite passing.
"""

from __future__ import annotations

import pytest

from modules.strategy_harness import (
    Direction,
    OrderRequest,
    OrderType,
)

# ---------- Default-MARKET backwards compat ----------


class TestMarketBackwardsCompat:
    def test_default_order_type_is_market(self) -> None:
        order = OrderRequest(
            instrument="AUDUSD",
            direction=Direction.LONG,
            lots=0.01,
            stop_price=0.65,
            target_price=0.66,
        )
        assert order.order_type == OrderType.MARKET
        assert order.limit_price is None
        assert order.stop_trigger_price is None
        assert order.expires_after_bars is None

    def test_market_with_explicit_type_works(self) -> None:
        # Some callers will start passing order_type=MARKET explicitly
        order = OrderRequest(
            instrument="AUDUSD",
            direction=Direction.SHORT,
            lots=0.02,
            stop_price=0.66,
            target_price=0.64,
            order_type=OrderType.MARKET,
        )
        assert order.order_type == OrderType.MARKET

    def test_market_rejects_limit_price(self) -> None:
        with pytest.raises(ValueError, match="must not set limit_price"):
            OrderRequest(
                instrument="AUDUSD",
                direction=Direction.LONG,
                lots=0.01,
                stop_price=0.65,
                target_price=0.66,
                limit_price=0.654,
            )

    def test_market_rejects_stop_trigger_price(self) -> None:
        with pytest.raises(ValueError, match="must not set stop_trigger_price"):
            OrderRequest(
                instrument="AUDUSD",
                direction=Direction.LONG,
                lots=0.01,
                stop_price=0.65,
                target_price=0.66,
                stop_trigger_price=0.655,
            )


# ---------- BUY_LIMIT / SELL_LIMIT validation ----------


class TestLimitOrders:
    def test_buy_limit_happy_path(self) -> None:
        order = OrderRequest(
            instrument="BTCUSD",
            direction=Direction.LONG,
            lots=0.05,
            stop_price=64500.0,
            target_price=66000.0,
            order_type=OrderType.BUY_LIMIT,
            limit_price=65000.0,
        )
        assert order.order_type == OrderType.BUY_LIMIT
        assert order.limit_price == 65000.0
        assert order.stop_trigger_price is None

    def test_sell_limit_happy_path(self) -> None:
        order = OrderRequest(
            instrument="BTCUSD",
            direction=Direction.SHORT,
            lots=0.05,
            stop_price=66000.0,
            target_price=64500.0,
            order_type=OrderType.SELL_LIMIT,
            limit_price=65500.0,
        )
        assert order.limit_price == 65500.0

    def test_buy_limit_without_limit_price_rejected(self) -> None:
        with pytest.raises(ValueError, match="buy_limit requires limit_price"):
            OrderRequest(
                instrument="BTCUSD",
                direction=Direction.LONG,
                lots=0.05,
                stop_price=64500.0,
                target_price=66000.0,
                order_type=OrderType.BUY_LIMIT,
            )

    def test_sell_limit_without_limit_price_rejected(self) -> None:
        with pytest.raises(ValueError, match="sell_limit requires limit_price"):
            OrderRequest(
                instrument="BTCUSD",
                direction=Direction.SHORT,
                lots=0.05,
                stop_price=66000.0,
                target_price=64500.0,
                order_type=OrderType.SELL_LIMIT,
            )

    def test_buy_limit_with_stop_trigger_price_rejected(self) -> None:
        with pytest.raises(ValueError, match="buy_limit must not set stop_trigger_price"):
            OrderRequest(
                instrument="BTCUSD",
                direction=Direction.LONG,
                lots=0.05,
                stop_price=64500.0,
                target_price=66000.0,
                order_type=OrderType.BUY_LIMIT,
                limit_price=65000.0,
                stop_trigger_price=65200.0,
            )


# ---------- BUY_STOP / SELL_STOP validation ----------


class TestStopOrders:
    def test_buy_stop_happy_path(self) -> None:
        order = OrderRequest(
            instrument="SOLUSD",
            direction=Direction.LONG,
            lots=1.0,
            stop_price=148.0,
            target_price=155.0,
            order_type=OrderType.BUY_STOP,
            stop_trigger_price=150.5,
        )
        assert order.order_type == OrderType.BUY_STOP
        assert order.stop_trigger_price == 150.5
        assert order.limit_price is None

    def test_sell_stop_happy_path(self) -> None:
        order = OrderRequest(
            instrument="SOLUSD",
            direction=Direction.SHORT,
            lots=1.0,
            stop_price=155.0,
            target_price=148.0,
            order_type=OrderType.SELL_STOP,
            stop_trigger_price=152.5,
        )
        assert order.stop_trigger_price == 152.5

    def test_buy_stop_without_stop_trigger_price_rejected(self) -> None:
        with pytest.raises(ValueError, match="buy_stop requires stop_trigger_price"):
            OrderRequest(
                instrument="SOLUSD",
                direction=Direction.LONG,
                lots=1.0,
                stop_price=148.0,
                target_price=155.0,
                order_type=OrderType.BUY_STOP,
            )

    def test_sell_stop_without_stop_trigger_price_rejected(self) -> None:
        with pytest.raises(ValueError, match="sell_stop requires stop_trigger_price"):
            OrderRequest(
                instrument="SOLUSD",
                direction=Direction.SHORT,
                lots=1.0,
                stop_price=155.0,
                target_price=148.0,
                order_type=OrderType.SELL_STOP,
            )

    def test_buy_stop_with_limit_price_rejected(self) -> None:
        with pytest.raises(ValueError, match="buy_stop must not set limit_price"):
            OrderRequest(
                instrument="SOLUSD",
                direction=Direction.LONG,
                lots=1.0,
                stop_price=148.0,
                target_price=155.0,
                order_type=OrderType.BUY_STOP,
                stop_trigger_price=150.5,
                limit_price=150.0,
            )


# ---------- Direction ↔ order_type sanity checks ----------


class TestDirectionSanity:
    def test_buy_limit_must_be_long(self) -> None:
        with pytest.raises(ValueError, match="buy_limit requires direction=LONG"):
            OrderRequest(
                instrument="BTCUSD",
                direction=Direction.SHORT,
                lots=0.05,
                stop_price=66000.0,
                target_price=64500.0,
                order_type=OrderType.BUY_LIMIT,
                limit_price=65000.0,
            )

    def test_sell_limit_must_be_short(self) -> None:
        with pytest.raises(ValueError, match="sell_limit requires direction=SHORT"):
            OrderRequest(
                instrument="BTCUSD",
                direction=Direction.LONG,
                lots=0.05,
                stop_price=64500.0,
                target_price=66000.0,
                order_type=OrderType.SELL_LIMIT,
                limit_price=65500.0,
            )

    def test_buy_stop_must_be_long(self) -> None:
        with pytest.raises(ValueError, match="buy_stop requires direction=LONG"):
            OrderRequest(
                instrument="SOLUSD",
                direction=Direction.SHORT,
                lots=1.0,
                stop_price=155.0,
                target_price=148.0,
                order_type=OrderType.BUY_STOP,
                stop_trigger_price=150.5,
            )

    def test_sell_stop_must_be_short(self) -> None:
        with pytest.raises(ValueError, match="sell_stop requires direction=SHORT"):
            OrderRequest(
                instrument="SOLUSD",
                direction=Direction.LONG,
                lots=1.0,
                stop_price=148.0,
                target_price=155.0,
                order_type=OrderType.SELL_STOP,
                stop_trigger_price=152.5,
            )


# ---------- expires_after_bars ----------


class TestExpiresAfterBars:
    def test_buy_limit_with_expiry(self) -> None:
        order = OrderRequest(
            instrument="BTCUSD",
            direction=Direction.LONG,
            lots=0.05,
            stop_price=64500.0,
            target_price=66000.0,
            order_type=OrderType.BUY_LIMIT,
            limit_price=65000.0,
            expires_after_bars=12,
        )
        assert order.expires_after_bars == 12

    def test_market_with_expiry_tolerated(self) -> None:
        """Per locked design — MARKET with expires_after_bars is tolerated
        (ignored by fill engine, not raised) for call-site ergonomics."""
        order = OrderRequest(
            instrument="AUDUSD",
            direction=Direction.LONG,
            lots=0.01,
            stop_price=0.65,
            target_price=0.66,
            expires_after_bars=24,
        )
        assert order.expires_after_bars == 24

    def test_none_expiry_default(self) -> None:
        order = OrderRequest(
            instrument="BTCUSD",
            direction=Direction.LONG,
            lots=0.05,
            stop_price=64500.0,
            target_price=66000.0,
            order_type=OrderType.BUY_LIMIT,
            limit_price=65000.0,
        )
        assert order.expires_after_bars is None


# ---------- Enum & exposure sanity ----------


class TestOrderTypeEnum:
    def test_all_5_types_defined(self) -> None:
        assert OrderType.MARKET.value == "market"
        assert OrderType.BUY_LIMIT.value == "buy_limit"
        assert OrderType.SELL_LIMIT.value == "sell_limit"
        assert OrderType.BUY_STOP.value == "buy_stop"
        assert OrderType.SELL_STOP.value == "sell_stop"

    def test_enum_membership(self) -> None:
        assert len(list(OrderType)) == 5

    def test_exposed_via_package(self) -> None:
        # Imports at the top of this file already prove the OrderType symbol
        # is in modules.strategy_harness. Assert __all__ contains it so
        # `from modules.strategy_harness import *` works for strategy authors.
        import modules.strategy_harness as sh

        assert "OrderType" in sh.__all__
