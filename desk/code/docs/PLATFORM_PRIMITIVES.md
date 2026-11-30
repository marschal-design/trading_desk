# Platform Primitives — what the desk platform offers strategies

**Last updated**: 2026-05-20
**Document version**: 1.5 (five order types — market plus limit/stop variants; cancel and
modify on open positions and on pending orders)
**Purpose**: Single reference for everything a strategy can rely on the platform to provide at runtime. Strategy authors use this to know what's available; platform developers use this to keep behaviour consistent.
**Related docs**: `STRATEGY_TEMPLATE_GUIDE.md` (how to write a template), `SHARED_LIBRARY_GUIDE.md` (helpers in `_shared/`), `BUS_TOPICS.md` (canonical topic list)

## Reading order

1. §1 Architecture overview — three layers (platform, shared, strategy)
2. §2 AccountHandle — order placement + position management (the primary strategy ↔ platform interface)
3. §3 Lifecycle events — spawn / start / stop / pause / resume / kill
4. §4 Trade events — FillEvent, CloseEvent, PartialCloseEvent, ModifyAckEvent, RejectedSignal
5. §5 Compliance & safety — news handling, time-in-trade, spread, margin, crisis
6. §6 Claude consults — pre-trade + active-trade pattern
7. §7 State persistence + heartbeat
8. §8 Quote stream + cost model
9. §9 Bus topics summary (cross-reference to BUS_TOPICS.md)

---

## 1. Architecture overview — three layers

```
┌──────────────────────────────────────────────────────────────┐
│ Layer 3 — Strategy template (desk/strategies/<name>/)        │
│   Decisions: WHEN to enter, WHEN to exit, OWN state.json     │
│   Per-instance: copy of strategy.py + own config.json        │
└──────────────────┬───────────────────────────────────────────┘
                   │ imports
                   ↓
┌──────────────────────────────────────────────────────────────┐
│ Layer 2 — Shared library (desk/strategies/_shared/)          │
│   Reusable building blocks: detectors, filters, indicators,   │
│   risk/exit helpers, utilities. Versioned per helper.        │
└──────────────────┬───────────────────────────────────────────┘
                   │ uses
                   ↓
┌──────────────────────────────────────────────────────────────┐
│ Layer 1 — Platform primitives (this document)                │
│   Order execution, lifecycle, journaling, compliance,         │
│   crisis, state persistence, news, Claude consults.          │
│   Strategy never touches the bus directly.                   │
└──────────────────────────────────────────────────────────────┘
```

**Key principle**: strategy code talks to platform via `AccountHandle` Protocol. Strategy doesn't know about the bus, the broker, the paper-trader subprocess, or any other infrastructure. Same strategy code runs on paper, demo, and live with no changes — only the `AccountHandle` implementation behind the scenes changes.

---

## 2. AccountHandle — primary strategy ↔ platform interface

Strategies receive an `AccountHandle` (`from modules.strategy_harness import AccountHandle`) in their `start(account_handle)` method. This Protocol abstracts execution: in production it's `BusAccountHandle` (publishes signals to bus, paper-trader or broker-bridge executes); in tests it's typically `MockAccountHandle` (synchronous in-process).

### 2.1 place_order

```python
def place_order(self, order: OrderRequest) -> PendingFill: ...
```

Submit an order. **Returns synchronously** with a `PendingFill` marker — the actual fill (or rejection) arrives later via `on_position_update(FillEvent)` (or `RejectedSignal`).

**OrderRequest fields**:

| Field | Type | Required? | Notes |
|---|---|---|---|
| `instrument` | str | yes | Symbol, e.g. "SOLUSD", "AUDUSD" |
| `direction` | Direction | yes | LONG / SHORT |
| `lots` | float | yes | Use `_shared.risk_calculator` to compute from risk_usd + sl_distance |
| `stop_price` | float | yes | Stop-loss level (price) |
| `target_price` | float | yes | Take-profit level (price) |
| `order_type` | OrderType | no (default MARKET) | MARKET / BUY_LIMIT / SELL_LIMIT / BUY_STOP / SELL_STOP |
| `limit_price` | float \| None | required for BUY_LIMIT / SELL_LIMIT | Validated by `__post_init__` |
| `stop_trigger_price` | float \| None | required for BUY_STOP / SELL_STOP | Validated by `__post_init__` |
| `expires_after_bars` | int \| None | no (default None = no expiry) | Limit/stop orders expire if not triggered |
| `max_bars_in_trade` | int \| None | no (default None = no limit) | Force-close after N bars in trade |
| `max_spread_pips` | float \| None | no | Pre-fill spread check; reject if current > max |
| `risk_at_entry_usd` | float \| None | no | Hint for journals; broker can override on fill |
| `target_at_entry_usd` | float \| None | no | Same |
| `extras` | dict | no | Reserved for strategy-specific hints |

**Five order types** (Phase 7+):

```python
class OrderType(StrEnum):
    MARKET = "market"  # fill at next-bar-open
    BUY_LIMIT = "buy_limit"  # fill when price drops to limit_price or lower
    SELL_LIMIT = "sell_limit"  # fill when price rises to limit_price or higher
    BUY_STOP = "buy_stop"  # trigger when price hits stop_trigger_price, then market fill
    SELL_STOP = "sell_stop"  # symmetric for short
```

Validation happens in `OrderRequest.__post_init__` — invalid combinations (e.g. BUY_LIMIT without `limit_price`) raise `ValueError` at construction time, before publish.

### 2.2 close_position

```python
def close_position(self, ticket: int, reason: str, fraction: float = 1.0) -> PendingFill: ...
```

Close a position fully or partially. Returns synchronously; the actual `CloseEvent` (or `PartialCloseEvent`) arrives via `on_position_update`.

- `fraction = 1.0` (default) → full close. Position removed, Trade row marked `closed`. Event: `CloseEvent`.
- `0.0 < fraction < 1.0` → partial close. Position remains open with reduced lots. Trade stays `status="open"`. New Leg row with `leg_type="partial_close"`. Event: `PartialCloseEvent`.

`reason` is a free-text label that ends up in `exit_reason` (full close) or `PartialCloseEvent.reason`. Conventional values:
- `"tp_hit"` / `"sl_hit"` — usually emitted BY platform, not strategy
- `"partial_tp1"` / `"partial_scale_out"` — strategy-emitted on partial
- `"news_force_close"` — emitted BY platform on news event
- `"crisis_kill"` — emitted BY platform on crisis
- `"time_stop"` — emitted BY platform on `max_bars_in_trade` reached
- `"manual_close"` — strategy decided to exit (no specific trigger)

Invalid `fraction` (not in `(0.0, 1.0]`) produces synthetic `RejectedSignal` with `reason="invalid_fraction"`.

### 2.3 modify_position

```python
def modify_position(
    self,
    ticket: int,
    stop_price: float | None = None,
    target_price: float | None = None,
    reason: str = "",
) -> PendingFill: ...
```

Modify SL and/or TP of an open position. Returns synchronously; `ModifyAckEvent` arrives via `on_position_update`. `None` fields = unchanged.

Common use: break-even move after partial TP1.

```python
# Canonical BE-move pattern
if isinstance(event, PartialCloseEvent):
    self.state["partial_taken"] = True
    self.account.modify_position(
        ticket=event.ticket_id,
        stop_price=self.state["entry_price"],
        reason="be_move",
    )
```

Validation:
- At least one of `stop_price` / `target_price` must be non-None → else `RejectedSignal reason="modify_no_change"`
- Position must exist in cache → else `RejectedSignal reason="unknown_ticket"`

### 2.4 cancel_order — cancel a pending limit/stop order

```python
def cancel_order(self, ticket: int, reason: str = "") -> PendingFill: ...
```

Cancel a pending limit or stop order before it triggers/fills. Strategy use case: setup invalidated by new data ("FVG voided by counter-move", "swing reference broken"), strategy decides to withdraw the order.

Returns synchronously with `PendingFill` marker. Outcome arrives via `on_position_update` as:
- `RejectedSignal(ticket_id, reason="cancelled_by_strategy", detail=<your reason>)` on success
- `RejectedSignal(ticket_id, reason="unknown_ticket", ...)` if ticket not pending (already filled, already expired, or never existed)

```python
# Strategy decides setup is dead
def on_candle(self, candle):
    pending_ticket = self.state.get("pending_ticket")
    if pending_ticket and self._setup_invalidated(candle):
        self.account.cancel_order(pending_ticket, reason="setup_invalidated")
        # Wait for RejectedSignal in on_position_update before clearing state


def on_position_update(self, event):
    if isinstance(event, RejectedSignal):
        if event.reason in (
            "cancelled_by_strategy",
            "order_expired",
            "news_cancelled",
            "unknown_ticket",
        ):
            self.state["pending"] = False
            self.state["pending_ticket"] = None
```

**Note**: `cancel_order` works ONLY on pending orders (orders that have not yet filled). For already-filled positions, use `close_position` instead. The two are distinct lifecycle states with distinct APIs.

### 2.5 modify_order — modify a pending limit/stop order

```python
def modify_order(
    self,
    ticket: int,
    limit_price: float | None = None,
    stop_trigger_price: float | None = None,
    stop_price: float | None = None,
    target_price: float | None = None,
    expires_after_bars: int | None = None,
    reason: str = "",
) -> PendingFill: ...
```

Modify a pending limit/stop order's parameters before it fills. Strategy use case: new candle data shifts the optimal entry level, strategy wants to re-target the limit instead of cancelling+re-placing.

All param fields are optional; `None` = unchanged. At least one must be non-None.

| Param | What changes |
|---|---|
| `limit_price` | New limit price (BUY_LIMIT / SELL_LIMIT orders only) |
| `stop_trigger_price` | New trigger price (BUY_STOP / SELL_STOP orders only) |
| `stop_price` | New SL the order will set ON fill |
| `target_price` | New TP the order will set ON fill |
| `expires_after_bars` | Extend or shorten expiry window |

Returns synchronously with `PendingFill`. Outcome arrives via `on_position_update` as:
- `OrderModifyAckEvent(...)` on success — carries new values; `None` fields = unchanged
- `RejectedSignal(reason="unknown_ticket", ...)` if ticket not pending
- `RejectedSignal(reason="modify_no_change", ...)` if all fields None
- `RejectedSignal(reason="invalid_modify", ...)` if changing a field that doesn't apply to the order type (e.g. `limit_price` on a BUY_STOP order)

```python
# Strategy adjusts limit on new swing reference
def on_candle(self, candle):
    pending_ticket = self.state.get("pending_ticket")
    if pending_ticket and self._better_limit_available(candle):
        new_limit = self._compute_new_limit_from(candle)
        self.account.modify_order(
            pending_ticket,
            limit_price=new_limit,
            reason="swing_shifted",
        )


def on_position_update(self, event):
    if isinstance(event, OrderModifyAckEvent):
        # Order modified — update strategy's cached expectation
        self.state["expected_limit_price"] = event.new_limit_price
```

**Note**: `modify_order` works ONLY on pending orders. For SL/TP changes on already-filled positions, use `modify_position` instead.

### 2.6 get_open_positions / get_account_state

Synchronous reads from local cache (eventually consistent with `journals.trades`):

```python
positions: list[PositionInfo] = self.account.get_open_positions()
account: AccountInfo = self.account.get_account_state()
```

Use these inside `on_candle` without bus round-trip latency. The cache is updated by `_apply_fill` / `_apply_close` / `_apply_partial_close` / `_apply_modify` callbacks from the orchestrator on trade events.

`PositionInfo` reflects current state (after partials, after modifies). `AccountInfo` snapshot updated by `account.state.<account_id>` bus events.

---

## 3. Lifecycle events

### 3.1 Spawn flow

```
UI / paper-lifecycle-manager publishes strategy.spawn_request
         ↓
OrchestratorWinglet receives → TemplateLoader.load(template_path) → instance_spawner.spawn(...)
         ↓ subprocess (in-process task in current implementation)
Strategy.__init__(instance_path) → init() → start(account_handle)
         ↓
strategy.spawn_completed.<instance_id> published on bus
         ↓
PaperTraderWinglet receives → registers instance for paper accounts
```

Strategy authors implement `init()` and `start(handle)`; the orchestrator handles the rest.

### 3.2 Lifecycle commands

| Command (bus topic) | What happens |
|---|---|
| `strategy.start_request.<id>` | Restarts a stopped instance in place (same folder/magic/`state.json`). `already_running` if it is up; `not_found` if it never existed. |
| `strategy.stop_request.<id>` | Calls `strategy.stop()`. State saved. Positions stay open (graceful). |
| `strategy.pause_request.<id>` | Same as stop. Pause = stopped state. |
| `strategy.resume_request.<id>` | Same as start |
| `crisis.kill_all` | Calls `strategy.on_crisis("kill_all")` (default: calls `strategy.kill()`). PaperTraderWinglet auto-closes all positions on affected accounts. |
| `strategy.spawn_request` | New instance (only if config.spawn_config present) |

Strategy hooks (in `StrategyBase`):

```python
def init(self) -> bool: ...  # read config, init state — called once at spawn
def start(self, account_handle) -> bool: ...  # connect to handle, ready to receive candles
def stop(self) -> bool: ...  # save state, don't auto-close positions
def kill(self) -> bool: ...  # EMERGENCY: close all positions immediately
def heartbeat(self) -> dict: ...  # rich health JSON, polled every 30s
def get_state(self) -> dict: ...  # full state dict for save_state_atomic
def update_config(self, diff: dict) -> bool: ...  # hot-reload bucket B (rejects bucket A)
```

---

## 4. Trade events (via `on_position_update`)

Strategies MUST implement `on_position_update(event)` (required ABC method, Phase 6d.3 contract). The event is a discriminated union:

```python
# Currently shipped (sub-phases up to 7c):
PositionUpdateEvent = (
    FillEvent
    | CloseEvent
    | PartialCloseEvent
    | ModifyAckEvent
    | OrderModifyAckEvent
    | RejectedSignal
)
```

Dispatch by `isinstance`. The strategy is responsible for updating its own state (`open_ticket`, `pending`, `partial_taken`, `be_moved`, etc.).

### 4.1 FillEvent

Order filled. Promote `pending` → `open` in strategy state.

```python
@dataclass(frozen=True)
class FillEvent:
    ticket_id: int  # matches PendingFill.ticket_id from place_order
    trade_id: str
    instrument: str
    direction: Direction
    lots: float
    fill_price: float
    fill_time: datetime
    stop_price: float
    target_price: float
    risk_at_entry_usd: float
    target_at_entry_usd: float
    rr_at_entry: float
    commission_usd: float
    slippage_pips: float
```

### 4.2 CloseEvent

Position fully closed. Clear all per-ticket state.

```python
@dataclass(frozen=True)
class CloseEvent:
    ticket_id: int
    trade_id: str
    instrument: str
    exit_price: float
    exit_time: datetime
    exit_reason: str  # tp_hit | sl_hit | partial_remainder_sl | time_stop | news_force_close | crisis_kill | order_expired | manual_close | ...
    r_multiple: float
    pnl_usd: float
```

### 4.3 PartialCloseEvent (Phase 7+ additive)

Part of position closed; remainder still open.

```python
@dataclass(frozen=True)
class PartialCloseEvent:
    ticket_id: int  # SAME id as the open position — DO NOT pop from strategy state
    trade_id: str
    instrument: str
    fraction_closed: float  # 0.0 < f < 1.0
    closed_lots: float  # absolute
    remaining_lots: float  # absolute
    exit_price: float
    exit_time: datetime
    reason: str
    partial_pnl_usd: float
    partial_r_multiple: float
```

Strategy must NOT pop `open_ticket` from its state on this event. Use a `partial_taken: bool` flag to prevent re-triggering.

### 4.4 ModifyAckEvent (Phase 7+ additive)

SL/TP changed. Strategy may use to update cached SL/TP in own state.

```python
@dataclass(frozen=True)
class ModifyAckEvent:
    ticket_id: int
    trade_id: str
    instrument: str
    new_stop_price: float | None  # None = unchanged
    new_target_price: float | None
    modified_at: datetime
    reason: str
```

### 4.5 OrderModifyAckEvent (Phase 7+ additive — pending order modification)

A pending limit/stop order's parameters were modified before fill. Strategy uses to update its own cached expectations of the order.

```python
@dataclass(frozen=True)
class OrderModifyAckEvent:
    ticket_id: int  # the pending order ticket
    instrument: str
    new_limit_price: float | None  # None = unchanged
    new_stop_trigger_price: float | None
    new_stop_price: float | None
    new_target_price: float | None
    new_expires_after_bars: int | None
    modified_at: datetime
    reason: str
```

**Distinction with `ModifyAckEvent`**:
- `ModifyAckEvent` — SL/TP changed on an **already-filled, open position** (via `modify_position`)
- `OrderModifyAckEvent` — pending limit/stop order's parameters changed **before fill** (via `modify_order`)

Two events, two lifecycle states, two methods. Symmetry intentional.

### 4.6 RejectedSignal

Order denied before fill. Strategy clears `pending` and may retry or skip.

```python
@dataclass(frozen=True)
class RejectedSignal:
    ticket_id: int
    instrument: str
    reason: str  # spread_too_wide | news_restricted | dd_breach | crisis_locked | gate_failed | quote_stale | insufficient_margin | invalid_fraction | modify_no_change | unknown_ticket | publish_failed | order_expired | cancelled_by_strategy | news_cancelled | invalid_modify
    detail: str
```

### 4.7 Canonical dispatch pattern

```python
def on_position_update(self, event):
    if isinstance(event, FillEvent):
        # Pending → open
        self.state["open_ticket"] = event.ticket_id
        self.state["entry_price"] = event.fill_price
        self.state["pending"] = False
        self.state["pending_ticket"] = None
        self.state["partial_taken"] = False
        self.state["be_moved"] = False
    elif isinstance(event, PartialCloseEvent):
        # Position remains open with reduced lots — do NOT pop open_ticket
        self.state["partial_taken"] = True
        # Optional follow-up: BE move on remainder
        if not self.state["be_moved"]:
            self.account.modify_position(
                ticket=event.ticket_id,
                stop_price=self.state["entry_price"],
                reason="be_move",
            )
    elif isinstance(event, ModifyAckEvent):
        # SL/TP changed on open position (e.g. BE-move ack)
        self.state["be_moved"] = True
    elif isinstance(event, OrderModifyAckEvent):
        # Pending order's limit_price / stop_trigger_price / SL / TP changed
        if event.new_limit_price is not None:
            self.state["expected_limit_price"] = event.new_limit_price
    elif isinstance(event, CloseEvent):
        # Final close — clear all per-ticket state
        self.state["open_ticket"] = None
        self.state["partial_taken"] = False
        self.state["be_moved"] = False
    elif isinstance(event, RejectedSignal):
        # Cancellation / news-cancel / order_expired / spread / margin / etc.
        # All clear the pending state since the order is no longer in flight
        self.state["pending"] = False
        self.state["pending_ticket"] = None
        # Optionally log per reason for diagnostics
```

**Lifecycle state transitions**:

```
                  ┌──────────────────────────────────────────┐
                  │                                          │
place_order  →  PENDING  ──[FillEvent]──→  OPEN  ──[CloseEvent]──→  CLOSED
                  │                          │
                  │                          ├──[PartialCloseEvent]──→ OPEN (reduced lots)
                  │                          │                          (back to OPEN; partial_taken=True)
                  │                          │
                  │                          ├──[ModifyAckEvent]──→ OPEN (SL/TP changed)
                  │                          │
                  │                          └──[CloseEvent on time_stop/news/crisis]──→ CLOSED
                  │
                  ├──[OrderModifyAckEvent]──→ PENDING (params changed)
                  │
                  └──[RejectedSignal]──→ CANCELLED
                       reasons: cancelled_by_strategy | news_cancelled |
                                order_expired | spread_too_wide |
                                insufficient_margin | dd_breach | etc.
```

Two distinct lifecycle states (PENDING, OPEN) with distinct APIs:
- **PENDING** → `cancel_order(ticket)` to abort, `modify_order(ticket, ...)` to retune
- **OPEN** → `close_position(ticket, fraction)` to exit (full or partial), `modify_position(ticket, ...)` to change SL/TP

---

## 5. Compliance & safety

### 5.1 News handling (Phase 7+ P1)

**Platform behaviour at T-70min restricted event** (FTMO-strict):

1. `news-importer` publishes `news.event_imminent.<event_id>` with affected currencies
2. `PaperTraderWinglet` (and future BrokerBridge for demo/live):
   - Auto-closes all open positions on affected accounts (exit_reason=`"news_force_close"`)
   - Cancels all pending limit/stop orders on affected accounts (RejectedSignal reason=`"news_cancelled"`)
3. `OrchestratorWinglet` dispatches `on_news_event(NewsEvent)` to every instance on affected accounts (informational only — strategy cannot prevent the auto-close)

```python
@dataclass(frozen=True)
class NewsEvent:
    event_id: str
    event_name: str  # "FOMC Rate Decision"
    impact: str  # "high" | "medium" | "low"
    currencies: list[str]  # ["USD"]
    scheduled_at: datetime  # UTC
    seconds_until: int
    is_restricted: bool  # FTMO restricted-event flag
    restriction_window_start: datetime  # typically T-70min
    restriction_window_end: datetime  # typically T+30min
```

**Why platform-enforced and not strategy-decided**: FTMO compliance non-negotiable. Strategy bug must not be able to leak an open trade through a news event. Strategy receives `on_news_event` for state-reflection + post-news re-arm logic, not for the action itself.

### 5.2 Time-in-trade enforcement (Phase 7+ P3)

Strategy sets `OrderRequest.max_bars_in_trade: int | None = None`. PaperTraderWinglet (and broker-bridge) counts bars since fill on the position's primary timeframe. At limit: force-close with `exit_reason="time_stop"`.

```python
order = OrderRequest(
    instrument="SOLUSD",
    direction=Direction.LONG,
    lots=0.5,
    stop_price=...,
    target_price=...,
    max_bars_in_trade=24,  # V17: max 24 × 5m bars = 2h
)
```

`None` (default) = no limit. Use `update_config` bucket B override to adjust per-instance.

### 5.3 Spread check (Phase 7+ P2) — ✅ shipped sub-7e

Strategy sets `OrderRequest.max_spread_pips: float | None = None`. Pre-publish gate:

- **Pre-publish** (BusAccountHandle.place_order, sub-7e): reads latest quote
  from `_latest_quotes[instrument]`. Rejection paths:
  - `RejectedSignal(reason="quote_stale")` — no quote cached, or quote
    timestamp >5s old, or malformed timestamp.
  - `RejectedSignal(reason="spread_too_wide")` — current `spread_pips`
    strictly greater than `max_spread_pips` (equality allowed). Detail
    field includes observed + max for diagnostics.
- **At fill time** (PaperTraderWinglet / future BrokerBridge): re-check
  on fill bar's quote (spread can change between signal and fill). Same
  rejection patterns. **Note**: paper fill currently doesn't re-check —
  the gate at signal time covers the only quote update in synth mode
  (1 quote per candle). Live path (Phase 8) WILL re-check at fill since
  ticks update at ~10Hz.

Quotes come from `quote-importer` module — see §8.

Strategies opt out by setting `max_spread_pips=None` (default). Strategies
that need spread protection (V17 SOL Liquidity Sweep Reversion: `max_spread_pips=5.0`)
must ALSO ensure the quote-importer winglet is booted in their environment;
otherwise gate rejects with `quote_stale` on every signal.

**Note for paper testing**: synth quotes are produced once per candle close.
A strategy that places orders mid-candle has a quote that's 1-2s old —
within the 5s threshold. A strategy on H1 candles has minute-old quotes
which exceed the threshold. For paper testing of spread-aware strategies,
either:
1. Skip the spread check on paper (`max_spread_pips=None`)
2. Synthesize on a lower TF (M1 candles → quotes every 60s, still stale)
3. Defer real spread testing to demo/live deployment (Phase 8 with real ticks)

### 5.4 Margin check (Phase 7+ P7) — helper ✅ shipped sub-7a; enforcement 🚧 Phase 8

Demo/live accounts only. Paper accounts skip this check (no broker
enforcing margin).

**Compute helper** (shipped sub-phase 7a in `_shared/risk_calculator/`):

```python
from strategies._shared.risk_calculator import compute_margin_required

margin = compute_margin_required(
    lots=0.5,
    instrument="AUDUSD",
    broker="icmarkets",
    price=0.65,
    leverage_fn=lambda broker, inst: 500.0,  # production: symbol-catalog lookup
)
# margin = 65.0 USD on a 1:500 leverage 0.5-lot AUDUSD position
```

**Runtime enforcement** (🚧 Phase 8 BrokerBridge):
- At fill time, BrokerBridge will compute: `margin_required = lots × contract_size × price ÷ leverage`
- Leverage resolved from `symbol-catalog` per (broker, instrument)
- If `free_margin < margin_required` → `RejectedSignal(reason="insufficient_margin")`
- `analytics.db.margin_rejections` table (sub-7e prep) will be written

For sub-7e, the SCHEMA + HELPER are ready. Runtime gate-check waits for
Phase 8 broker bridge since `free_margin` requires a live MT5 connection.
Strategy code can use `compute_margin_required` today for client-side
position-size sanity checking before issuing `place_order`.

### 5.5 Crisis kill

`crisis.kill_all` bus event → all instances receive `on_crisis("kill_all")` → default implementation calls `self.kill()` which should close all positions. PaperTraderWinglet additionally force-closes any positions the strategy didn't close.

Strategy may override `on_crisis(mode)` for custom handling, but **must** ensure positions can be force-closed by platform regardless of strategy state.

---

## 6. Claude consults (Phase 7+ P5)

Strategy can request Claude veto on a setup before placing the order. Optional, declared per-strategy in `default_config.json.claude_consults.pre_trade.enabled`.

### 6.1 Pre-trade consult pattern

```python
def on_candle(self, candle):
    if self._signal_fires(candle):
        setup = {
            "instrument": candle.symbol,
            "direction": "long",
            "entry": candle.close,
            "stop": ...,
            "target": ...,
            "htf_bias": self.state["htf_bias"],
            "rr": ...,
            # ...other context Claude needs
        }
        decision = self.claude_consult(setup)
        if decision.approved:
            self.state["pending"] = True
            self.account.place_order(...)
```

`claude_consult` is a `StrategyBase` method. It works unconditionally — if consults are disabled in the strategy's `default_config.json.claude_consults.pre_trade.enabled`, the call returns `ConsultDecision(approved=True, source="fallback_disabled")` in <1ms with no subprocess / cache I/O:

```python
def claude_consult(self, setup: dict) -> ConsultDecision:
    """Synchronous Claude consult with caching + timeout fallback."""
```

Runner injection happens during spawn. `OrchestratorWinglet._handle_spawn_request` reads `default_config.claude_consults` post-instantiation and sets `strategy._consult_runner` + `_consult_pre_trade_config` + `_consult_active_trade_config` + `_strategy_id_for_consult` + `_instance_id_for_consult` only when at least one type is enabled. Templates that don't declare consults keep `runner=None` at init time — `claude_consult()` falls through to the disabled fast-path.

### 6.2 ConsultDecision payload

```python
@dataclass(frozen=True)
class ConsultDecision:
    approved: bool
    reason: str  # short explanation
    confidence: float | None  # 0-1 if Claude provided
    source: str  # "claude" | "cache" | "fallback_timeout" | "fallback_disabled"
    latency_ms: int
```

### 6.3 Caching

- Cache key: hash of `(strat_id, setup_dict_sorted)`
- Storage: `cache.db.claude_consult_cache` table
- TTL: 1 hour
- Size limit: 10k entries per strategy (LRU eviction)
- Cache hit: synchronous return, no Claude call

### 6.4 Timeout + fallback

- Per-strat configurable in `default_config.json.claude_consults.pre_trade.timeout_seconds` (default 5s)
- Per-strat configurable fallback decision in `claude_consults.pre_trade.on_timeout` (default `"approve"`; `"deny"` or `"reject"` also allowed)

### 6.5 Sensitive data redaction

- Full prompt (which may contain account balance, positions) → stored in `cache.db` row only; deleted at TTL expiry
- Audit log (`logs.db.audit_events`) records: `prompt_hash + decision + latency_ms + source` — NEVER full prompt content

### 6.6 Active-trade consults

For periodic review of an open position (e.g. every N candles, or when price crosses a defined level), strategies call `self.claude_consult_active_trade(setup_dict)` directly from their own handlers. Same plumbing as pre-trade but routed through `_consult_active_trade_config` so the on_timeout / on_error / TTL settings can differ from the pre-trade variant.

```python
def claude_consult_active_trade(self, setup: dict) -> ConsultDecision:
    """Synchronous active-trade Claude consult — separate config from pre-trade."""
```

The platform does **not** maintain a timer for active-trade consults — strategies own the cadence. Calling every candle is allowed but wasteful (cache hits dominate); typical: every N bars or on triggers like "price hit fib 0.5".

### 6.7 Disabled mode

If `claude_consults.pre_trade.enabled=false`, `self.claude_consult(...)` returns `ConsultDecision(approved=True, source="fallback_disabled")` immediately without any bus traffic. Strategy must have a deterministic fallback rule that works in disabled mode. Test `test_claude_disabled_mode.py` validates this (see STRATEGY_TEMPLATE_GUIDE §5).

---

## 7. State persistence + heartbeat

### 7.1 state.json

Strategy state lives in `<db root>/instances/<instance_id>/state.json`. The orchestrator polls `strategy.get_state()` periodically (every ~30s) and writes atomically:

```
state.json     ← canonical
state.prev.json ← prior version, fallback if state.json is corrupt
```

Atomic write pattern: write to `state.tmp.json`, rename to `state.json` (rename is atomic on Windows/Linux), keep prior as `state.prev.json`.

On startup: `load_state_with_fallback(path)` tries `state.json` first, falls back to `state.prev.json` if corrupt.

**Serialization rule**: state must be JSON-serializable. `set` → list (use `sorted(...)` in `get_state()`, convert back in `init()`).

### 7.2 Heartbeat

`strategy.heartbeat()` returns a dict every 30s:

```python
return {
    "status": self.state.get("mode", "running"),
    "memory_mb": ...,
    "cpu_percent": ...,
    "last_action": self.state.get("last_action"),
    "open_positions_count": len(self.state.get("open_tickets", [])),
    "extra": {...},  # strategy-specific
}
```

Published as `strategy.heartbeat.<instance_id>`. Subscribed by logging-module + UI.

---

## 8. Quote stream + cost model

### 8.1 Quote stream — `quote-importer` module ✅ shipped sub-phase 7d

Bus topic `quote.<instrument>` with payload:

```python
{
    "bid": float,
    "ask": float,
    "spread": float,  # ask - bid
    "spread_pips": float,  # in pips per instrument
    "timestamp": datetime,
    "source": str,  # "synth" (paper) | "mt5_<account_id>" (live)
}
```

**Per account type**:
- Paper: ✅ synthesized once per candle close (`bid = close - half_spread`, `ask = close + half_spread` from cost_model). One Quote per candle, source="synth".
- Demo/live: 🚧 deferred to Phase 8 (broker bridge with MT5 `SymbolInfoTick` polling). Topic + payload contract identical.

**Strategy access**: not directly — but spread is automatically checked at gate-time (see §5.3, wires up in sub-phase 7e). Latest quote per instrument is cached in:
- `PaperTraderWinglet._latest_quotes` (used for fill-time spread re-check in 7e)
- `BusAccountHandle._latest_quotes` (used for pre-publish spread gate in 7e)

**Aggregation**: per-minute roll-up to `analytics.db.quote_aggregates`
(instrument, minute_utc, source, open_bid, open_ask, avg/max/min_spread,
sample_count). Tick-level quotes NOT persisted — storage stays bounded at
~60 rows/hour/instrument.

### 8.2 Cost model

`modules.paper_trader.cost_model.CostModel` per (broker, instrument):
- `half_spread_price` — half-spread in price units
- `commission_per_lot_usd`
- `slippage_pips`
- `slippage_price()` — slippage converted to price delta
- `pnl_in_usd(direction, entry, exit, lots)` — PnL calc with correct contract_size

Loaded from `desk/paper/default_costs.json` at PaperTraderWinglet startup. Phase 7+ P12 adds `live_cost_snapshot` (24h-rolling avg from broker) as authoritative source for live mode.

---

## 9. Bus topics summary

Canonical list: `BUS_TOPICS.md`. Relevant for strategies:

| Direction | Topic | Use |
|---|---|---|
| ← strategy | `strategy.signal.<strategy_id>.<instance_id>` | place_order publishes here |
| ← strategy | `strategy.close_request.<instance_id>` | close_position publishes here (with optional fraction) |
| ← strategy | `strategy.modify_request.<instance_id>` | modify_position publishes here (open position SL/TP) |
| ← strategy | `strategy.cancel_order_request.<instance_id>` | cancel_order publishes here (pending order cancel) |
| ← strategy | `strategy.modify_order_request.<instance_id>` | modify_order publishes here (pending order params) |
| → strategy | `strategy.trade_opened.<instance_id>` | FillEvent payload → on_position_update |
| → strategy | `strategy.trade_closed.<instance_id>` | CloseEvent → on_position_update |
| → strategy | `strategy.trade_partial_closed.<instance_id>` | PartialCloseEvent → on_position_update |
| → strategy | `strategy.trade_modified.<instance_id>` | ModifyAckEvent (open position) → on_position_update |
| → strategy | `strategy.order_modified.<instance_id>` | OrderModifyAckEvent (pending order) → on_position_update |
| → strategy | `strategy.trade_rejected.<instance_id>` | RejectedSignal (any rejection, incl. cancellations) → on_position_update |
| → strategy | `candles.<instrument>.<tf>` | bar → on_candle (only for declared instruments + timeframes) |
| → strategy | `news.event_imminent.<event_id>` | NewsEvent → on_news_event |
| → strategy | `crisis.*` | on_crisis(mode) |

Claude consults (P5, shipped 7g) are NOT bus-routed — `ClaudeConsultRunner` shells `claude -p` as a direct in-process subprocess, with caching in `cache.db.claude_consult_cache` and redacted audit via `logs.audit`. No `claude_admin.*` topics exist.

Strategies never directly publish or subscribe to these — `AccountHandle` and `StrategyBase` hooks handle the bus layer.

---

## Appendix A — Migration history (interface versions)

| Version | Date | Change | Strategy impact |
|---|---|---|---|
| v1 | <2026-05-13 | Original (`place_order` returns synchronous `Fill`/`Reject`) | DEPRECATED — TemplateLoader rejects v1 templates |
| v2 | 2026-05-13 (Phase 6d.3) | `place_order` returns `PendingFill`; `on_position_update(event)` required ABC method | Current standard |
| v2 additive | 2026-05-18 (Phase 7 prep) | `close_position(fraction=...)` for partial close; new `modify_position(...)` method; `PartialCloseEvent` + `ModifyAckEvent` added to PositionUpdateEvent union | Non-breaking: defaults preserve v2 behaviour for existing strats; new strats may opt in to scale-out + BE-move patterns |
| v2 + Phase 7 features | 2026-05-18+ | Order types (limit/stop) + pending order management (`cancel_order`, `modify_order`, `OrderModifyAckEvent`), news dispatch hook, time-in-trade, spread/margin checks, Claude consults, quote stream | Additive — strategies opt in per feature via OrderRequest fields or module.json declarations |

No v3 planned. Phase 7 additions are all non-breaking on v2.

---

## Appendix B — Cross-references

| Need to know about | Look at |
|---|---|
| How to write a template | `STRATEGY_TEMPLATE_GUIDE.md` (file structure, tests, docs, versioning) |
| Helpers in `_shared/` | `SHARED_LIBRARY_GUIDE.md` (catalog, versioning, usage) |
| Bus topic naming + payloads | `BUS_TOPICS.md` |
| Module specs (paper_trader, news_importer, etc.) | `ARCHITECTURE.md` |
| Database schemas | `DATABASE.md` |
| Log retention + audit chain | `DATABASE.md` (logs.db) |
| Processes and module responsibilities | `ARCHITECTURE.md` |
