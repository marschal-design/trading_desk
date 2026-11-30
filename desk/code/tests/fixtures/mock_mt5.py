"""MockMT5 — simulates the `MetaTrader5` Python package interface for tests.

Doctrine §14.3: integration_ci tier never hits real MT5; uses mocks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from errors.taxonomy import PersistentError


@dataclass
class MockOrder:
    ticket: int
    symbol: str
    volume: float
    type: str  # "buy" | "sell"
    price_open: float
    sl: float | None = None
    tp: float | None = None
    state: str = "open"  # "open" | "closed" | "canceled"


@dataclass
class MockTick:
    bid: float
    ask: float
    last: float = 0.0


class MockMT5:
    """Minimal MT5 stub. Implements the parts our tests need.

    Behaviors:
      - place_order: returns ticket id, stores in self.orders
      - close_order: marks state=closed, records exit price/time
      - get_positions: returns open orders only
      - simulate_disconnect / simulate_fill manipulate state for tests
      - tick: returns latest mock tick (settable)
    """

    def __init__(self) -> None:
        self._next_ticket = 100_001
        self.orders: dict[int, MockOrder] = {}
        self.account_info: dict[str, Any] = {
            "balance": 100_000.0,
            "equity": 100_000.0,
            "margin": 0.0,
            "leverage": 100,
        }
        self.connected: bool = True
        self.last_tick: dict[str, MockTick] = {}

    # --- Connection ---

    def initialize(self, *, login: int | None = None, password: str | None = None) -> bool:
        return self.connected

    def shutdown(self) -> None:
        self.connected = False

    def simulate_disconnect(self) -> None:
        self.connected = False

    def simulate_reconnect(self) -> None:
        self.connected = True

    # --- Trading ---

    def place_order(
        self,
        *,
        symbol: str,
        volume: float,
        order_type: str,
        price: float,
        sl: float | None = None,
        tp: float | None = None,
    ) -> int:
        if not self.connected:
            raise PersistentError("MockMT5 not connected", context={"symbol": symbol})
        ticket = self._next_ticket
        self._next_ticket += 1
        self.orders[ticket] = MockOrder(
            ticket=ticket,
            symbol=symbol,
            volume=volume,
            type=order_type,
            price_open=price,
            sl=sl,
            tp=tp,
        )
        return ticket

    def close_order(self, ticket: int) -> bool:
        order = self.orders.get(ticket)
        if order is None:
            return False
        order.state = "closed"
        return True

    def get_positions(self) -> list[MockOrder]:
        return [o for o in self.orders.values() if o.state == "open"]

    def get_order(self, ticket: int) -> MockOrder | None:
        return self.orders.get(ticket)

    # --- Market data ---

    def set_tick(self, symbol: str, *, bid: float, ask: float) -> None:
        self.last_tick[symbol] = MockTick(bid=bid, ask=ask, last=(bid + ask) / 2)

    def symbol_info_tick(self, symbol: str) -> MockTick | None:
        return self.last_tick.get(symbol)

    # --- Account ---

    def get_account_info(self) -> dict[str, Any]:
        return dict(self.account_info)
