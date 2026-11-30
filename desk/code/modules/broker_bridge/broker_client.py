"""BrokerClient seam — the narrow boundary between the platform and a broker.

`LiveAccountHandle` + `BrokerBridgeWinglet` talk to this Protocol only, never to
MetaTrader5 directly. That keeps the whole live-execution path CI-testable against
`MockBrokerClient`; the real `Mt5BrokerClient` (Phase 9.E step 7) is the only place
the MetaTrader5 package is touched.

Design (Phase 9.E decision C — minimal, extend later):
  - ONE connection per account × terminal (the MetaTrader5 one-init-per-process rule
    lives at the Mt5BrokerClient impl; the bridge runs in a per-account subprocess).
  - Orders carry a `magic` (the per-instance magic from 9.B) so a fill/position is
    self-attributable to its instance at the broker — this is what lets V10a/V10b/V11
    share one account+instrument without modify/cancel hitting the wrong trade.
  - Methods are synchronous + blocking (MT5's API is); the bridge calls them off the
    event loop (asyncio.to_thread) so the bus stays responsive.

Broker-neutral types only — no MT5 enums/handles leak across this seam.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from errors.taxonomy import TransientError


class BrokerError(TransientError):
    """A broker call failed (rejected order, connection dropped, timeout).

    Transient by default: the supervisor / bridge may retry or escalate. The
    Mt5BrokerClient wraps MT5 retcodes into this; MockBrokerClient raises it on
    configured failure injection.
    """


class OrderSide(StrEnum):
    BUY = "buy"
    SELL = "sell"


@dataclass(frozen=True)
class BrokerOrderResult:
    """Outcome of a send/modify/close/cancel call.

    `ticket` is the BROKER's order/position id (not the platform's synthetic
    ticket). The bridge maps it onto the platform Trade. For a market send that
    fills immediately, `fill_price`/`fill_time` are populated; for a resting
    order they may be None until a later fill is observed.
    """

    ok: bool
    ticket: int | None
    fill_price: float | None = None
    fill_time: datetime | None = None
    filled_lots: float | None = None
    commission: float = 0.0  # real commission+swap from the broker deal (decision #6)
    realized_pnl: float = 0.0  # realized PnL of a CLOSING deal (0.0 on an open)
    reason: str = ""  # broker message / rejection reason


@dataclass(frozen=True)
class BrokerPosition:
    """A position currently open at the broker (from positions_get).

    Used for reconciliation (9.E step 6): compare the broker's open positions —
    keyed/filterable by `magic` — against the platform's strategy-state.
    """

    ticket: int
    magic: int
    instrument: str
    side: OrderSide
    lots: float
    entry_price: float
    stop_price: float
    target_price: float
    opened_at: datetime | None = None


@dataclass(frozen=True)
class BrokerAccountInfo:
    """Account financials from account_info — the demo/live account.state source.

    Mirrors the fields AccountStateProvider needs to build an AccountSnapshot.
    """

    account_id: str
    balance: float
    equity: float
    margin: float = 0.0
    free_margin: float = 0.0
    margin_level_pct: float = 0.0
    currency: str = "USD"


@runtime_checkable
class BrokerClient(Protocol):
    """Narrow broker boundary. One instance == one account × terminal connection."""

    @property
    def account_id(self) -> str: ...

    def connect(self) -> None:
        """Establish/verify the broker session. Idempotent. Raises BrokerError
        on unrecoverable login/init failure.
        """
        ...

    def close(self) -> None:
        """Tear down the broker session. Idempotent."""
        ...

    def order_send(
        self,
        *,
        instrument: str,
        side: OrderSide,
        lots: float,
        magic: int,
        stop_price: float | None = None,
        target_price: float | None = None,
        comment: str = "",
    ) -> BrokerOrderResult:
        """Place a MARKET order tagged with `magic`. Returns the broker ticket +
        (for an immediate fill) fill price/time.
        """
        ...

    def modify_position(
        self,
        *,
        ticket: int,
        stop_price: float | None = None,
        target_price: float | None = None,
    ) -> BrokerOrderResult:
        """Change SL/TP of an open position by broker ticket."""
        ...

    def close_position(self, *, ticket: int, lots: float | None = None) -> BrokerOrderResult:
        """Close a position (full, or `lots` for a partial). Returns the fill."""
        ...

    def cancel_order(self, *, ticket: int) -> BrokerOrderResult:
        """Cancel a resting (pending) order by broker ticket."""
        ...

    def positions_get(self, *, magic: int | None = None) -> list[BrokerPosition]:
        """All open positions, optionally filtered to one instance's `magic`.
        Used for reconciliation on (re)start.
        """
        ...

    def account_info(self) -> BrokerAccountInfo:
        """Current account financials (balance/equity/margin)."""
        ...

    def margin_required(self, *, instrument: str, side: OrderSide, lots: float) -> float | None:
        """USD margin to open `lots` of `instrument` at current price, or None if it
        can't be computed. The bridge fail-closes a trade whose margin > free_margin
        (gatekeeper: the last broker chokepoint refuses an unaffordable order)."""
        ...


# ---------- Deterministic in-memory mock (CI) ----------


@dataclass
class _MockOpen:
    ticket: int
    magic: int
    instrument: str
    side: OrderSide
    lots: float
    entry_price: float
    stop_price: float
    target_price: float
    opened_at: datetime | None


class MockBrokerClient:
    """Deterministic in-memory BrokerClient for tests (Phase 9.E step 1).

    Fills market orders immediately at a configurable price (default: a fixed
    `fill_price`, or per-instrument via `prices`). No randomness, no wall-clock —
    fill_time comes from `clock()` if provided, else stays None (caller stamps).
    Tracks open positions so positions_get / reconciliation can be exercised.

    Failure injection: set `fail_next_send=True` (or `fail_all_sends`) to make
    order_send raise BrokerError — for testing the bridge's rejection path.
    """

    def __init__(
        self,
        *,
        account_id: str,
        balance: float = 100_000.0,
        prices: dict[str, float] | None = None,
        default_fill_price: float = 100.0,
        commission_per_order: float = 0.0,
        clock=None,  # noqa: ANN001 — optional () -> datetime
    ) -> None:
        self._account_id = account_id
        self._balance = balance
        self._equity = balance
        self._prices = dict(prices or {})
        self._default_fill_price = default_fill_price
        self._commission_per_order = commission_per_order
        self._clock = clock
        self._connected = False
        self._next_ticket = 5_000_000  # broker-ticket space, distinct from paper
        self._open: dict[int, _MockOpen] = {}
        self.fail_next_send = False
        self.fail_all_sends = False
        # Observability for assertions
        self.sent_orders: list[dict] = []
        self.modified: list[dict] = []
        self.closed: list[dict] = []
        self.cancelled: list[int] = []

    @property
    def account_id(self) -> str:
        return self._account_id

    def connect(self) -> None:
        self._connected = True

    def close(self) -> None:
        self._connected = False

    def _price_for(self, instrument: str) -> float:
        return self._prices.get(instrument, self._default_fill_price)

    def _now(self) -> datetime | None:
        return self._clock() if self._clock is not None else None

    def order_send(
        self,
        *,
        instrument: str,
        side: OrderSide,
        lots: float,
        magic: int,
        stop_price: float | None = None,
        target_price: float | None = None,
        comment: str = "",
    ) -> BrokerOrderResult:
        if self.fail_all_sends or self.fail_next_send:
            self.fail_next_send = False
            raise BrokerError(
                "mock order_send failure (injected)",
                context={"instrument": instrument, "magic": magic},
            )
        ticket = self._next_ticket
        self._next_ticket += 1
        price = self._price_for(instrument)
        ft = self._now()
        self._open[ticket] = _MockOpen(
            ticket=ticket,
            magic=magic,
            instrument=instrument,
            side=side,
            lots=lots,
            entry_price=price,
            stop_price=stop_price if stop_price is not None else 0.0,
            target_price=target_price if target_price is not None else 0.0,
            opened_at=ft,
        )
        self.sent_orders.append(
            {
                "instrument": instrument,
                "side": side,
                "lots": lots,
                "magic": magic,
                "stop_price": stop_price,
                "target_price": target_price,
                "ticket": ticket,
            }
        )
        return BrokerOrderResult(
            ok=True,
            ticket=ticket,
            fill_price=price,
            fill_time=ft,
            filled_lots=lots,
            commission=self._commission_per_order,
        )

    def modify_position(
        self, *, ticket: int, stop_price: float | None = None, target_price: float | None = None
    ) -> BrokerOrderResult:
        pos = self._open.get(ticket)
        if pos is None:
            return BrokerOrderResult(ok=False, ticket=ticket, reason="unknown_ticket")
        if stop_price is not None:
            pos.stop_price = stop_price
        if target_price is not None:
            pos.target_price = target_price
        self.modified.append(
            {"ticket": ticket, "stop_price": stop_price, "target_price": target_price}
        )
        return BrokerOrderResult(ok=True, ticket=ticket)

    def close_position(self, *, ticket: int, lots: float | None = None) -> BrokerOrderResult:
        pos = self._open.get(ticket)
        if pos is None:
            return BrokerOrderResult(ok=False, ticket=ticket, reason="unknown_ticket")
        price = self._price_for(pos.instrument)
        close_lots = pos.lots if lots is None else min(lots, pos.lots)
        remaining = pos.lots - close_lots
        if remaining <= 1e-12:
            self._open.pop(ticket, None)
        else:
            pos.lots = remaining
        self.closed.append({"ticket": ticket, "lots": close_lots})
        # Deterministic realized PnL from the price move (no contract multiplier in
        # the mock — a faithful sign + magnitude is enough for CI wiring checks).
        sign = 1.0 if pos.side == OrderSide.BUY else -1.0
        realized = (price - pos.entry_price) * sign * close_lots
        return BrokerOrderResult(
            ok=True,
            ticket=ticket,
            fill_price=price,
            fill_time=self._now(),
            filled_lots=close_lots,
            commission=self._commission_per_order,
            realized_pnl=realized,
        )

    def cancel_order(self, *, ticket: int) -> BrokerOrderResult:
        self.cancelled.append(ticket)
        existed = self._open.pop(ticket, None) is not None
        return BrokerOrderResult(
            ok=existed, ticket=ticket, reason="" if existed else "unknown_ticket"
        )

    def positions_get(self, *, magic: int | None = None) -> list[BrokerPosition]:
        out: list[BrokerPosition] = []
        for pos in self._open.values():
            if magic is not None and pos.magic != magic:
                continue
            out.append(
                BrokerPosition(
                    ticket=pos.ticket,
                    magic=pos.magic,
                    instrument=pos.instrument,
                    side=pos.side,
                    lots=pos.lots,
                    entry_price=pos.entry_price,
                    stop_price=pos.stop_price,
                    target_price=pos.target_price,
                    opened_at=pos.opened_at,
                )
            )
        return out

    def account_info(self) -> BrokerAccountInfo:
        return BrokerAccountInfo(
            account_id=self._account_id,
            balance=self._balance,
            equity=self._equity,
            free_margin=self._equity,
        )

    def margin_required(self, *, instrument: str, side: OrderSide, lots: float) -> float | None:
        # Deterministic stand-in: notional (1:1) so tests can force over-margin.
        return lots * self._prices.get(instrument, 0.0)

    # ---- test helper: simulate equity moving (for DD / state tests) ----
    def set_equity(self, equity: float) -> None:
        self._equity = equity
