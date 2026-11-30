# Strategy Template Guide

**Last updated**: 2026-11-30
**Document version**: 3.5 (§3.3 template_extras; §2.5 importing a folder into a running platform)
**Purpose**: How to write, test, document, deploy, and version a strategy template in `desk/strategies/`. Strategy author's primary reference.
**Related docs**:
- `PLATFORM_PRIMITIVES.md` — what platform offers (order types, lifecycle events, news/time/spread/margin, Claude consults)
- `SHARED_LIBRARY_GUIDE.md` — helpers in `_shared/` (BOS, FVG, sweep, ATR, partial exits, etc.)
- `ARCHITECTURE.md`, `DATABASE.md`, `BUS_TOPICS.md` — system-level references

## Reading order

1. §1 Quick recipe (skim if first port)
2. §2 Folder structure — §2.5 is the import flow for a finished template
3. §3 module.json + default_config.json
4. §4 strategy.py contract (refer to PLATFORM_PRIMITIVES.md for full details)
5. §5 Tests requirements (6+1 categories)
6. §6 Documentation requirements (4 mandatory docs)
7. §7 Versioning + lifecycle
8. §8 Multi-instrument modes
9. §9 Cross-references

---

## 1. Quick recipe — porting a strategy

Once research validates a strategy, port to platform in this order:

| # | Step | Reference |
|---|------|-----------|
| 1 | Confirm research validation gates met (in-sample + out-of-sample positive, rolling stability, cost stress) | your own research record |
| 2 | Pick magic number; verify unused in `platform.db.strategies` | §3 |
| 3 | Mirror dummy_strategy structure | §2 + `tests/fixtures/dummy_strategy/` |
| 4 | Fill `module.json` (interface_version: 2, magic, instruments, timeframes, deployment_mode, shared_library_deps, validation block) | §3 |
| 5 | Fill `default_config.json` (bucket A locked + bucket B overrideable) | §3 |
| 6 | Implement `strategy.py` — 7 methods + `on_position_update` | §4 + `PLATFORM_PRIMITIVES.md` §2-§4 |
| 7 | Write 6+1 tests from stencils | §5 |
| 8 | Write 4 required docs | §6 |
| 9 | Run `pytest tests/strategies/<name>/` — all green | §5 CI gate |
| 10 | Boot via `scripts/dev_runner.py` (auto-spawn flow) — orchestrator loads your template | §4.5 |

### 1.1 From an idea to a running instance

```
your research notes / scripts                     ← experimental, not shipped
                              ↓ (manual port, clean rewrite — no legacy code copy)
desk/strategies/<name>/                            ← canonical template
                              ↓ (spawn an instance)
<db root>/instances/<name>.<magic>.<account>.<run>/ ← runtime instance
```

### 1.2 Hoofdregel: no legacy code in `desk/`

Patterns / algorithms can be reused (BOS detection, ATR math, FVG logic) — code itself is fresh-written with:
- Type hints everywhere
- Tests from day 1
- Consistent naming
- Per-module documentation

`desk/strategies/` = clean slate. Research stays separate for experimental work.

### 1.3 Interface version

Templates set `interface_version: 2` in `module.json`. TemplateLoader rejects v1 templates with migration hint.

**Phase 7+ additive (non-breaking on v2)**:
- `close_position(fraction=...)` for partial exits — see `PLATFORM_PRIMITIVES.md` §2.2
- `modify_position(...)` for SL/TP changes on OPEN positions — see `PLATFORM_PRIMITIVES.md` §2.3
- `cancel_order(...)` / `modify_order(...)` for PENDING limit/stop orders — see `PLATFORM_PRIMITIVES.md` §2.4-2.5 (sub-7h)
- New event types `PartialCloseEvent`, `ModifyAckEvent`, `OrderModifyAckEvent` in `on_position_update` dispatch
- New `OrderRequest` fields: `order_type` (MARKET / BUY_LIMIT / SELL_LIMIT / BUY_STOP / SELL_STOP), `limit_price`, `stop_trigger_price`, `expires_after_bars`, `max_bars_in_trade`, `max_spread_pips`
- New `module.json` blocks: `shared_library_deps`, `claude_consults`

All defaults preserve v2 behaviour (`order_type=MARKET`, no expiry, no spread cap). Strategies opt-in to new features per-OrderRequest or in `module.json`.

### 1.3.1 OrderType cheat-sheet (sub-7h)

```python
from modules.strategy_harness import (
    Direction,
    OrderRequest,
    OrderType,
)

# MARKET (default) — fills at next-bar open + slippage
self.account.place_order(
    OrderRequest(
        instrument="SOLUSD",
        direction=Direction.LONG,
        lots=1.0,
        stop_price=148.0,
        target_price=155.0,
    )
)

# BUY_LIMIT — rests at limit_price; fills EXACT when bar.low <= limit_price
self.account.place_order(
    OrderRequest(
        instrument="SOLUSD",
        direction=Direction.LONG,
        lots=1.0,
        stop_price=148.0,
        target_price=155.0,
        order_type=OrderType.BUY_LIMIT,
        limit_price=149.5,
        expires_after_bars=12,
    )
)

# BUY_STOP — triggers on bar where bar.high >= stop_trigger_price,
# then fills on the NEXT bar's open + slippage (MARKET-style)
self.account.place_order(
    OrderRequest(
        instrument="SOLUSD",
        direction=Direction.LONG,
        lots=1.0,
        stop_price=149.0,
        target_price=156.0,
        order_type=OrderType.BUY_STOP,
        stop_trigger_price=152.5,
        expires_after_bars=8,
    )
)

# Mirror types: SELL_LIMIT (bar.high >= limit), SELL_STOP (bar.low <= trigger).
# Direction MUST match: BUY_* → LONG, SELL_* → SHORT (validated in __post_init__).
```

`expires_after_bars` is optional; without it the order rests indefinitely until fill, cancel, or news-cancel sweep. News T-70min auto-cancels pending orders on affected currencies.

> **Pending entries are paper-only today.** The paper engine queues and fills
> LIMIT/STOP orders as described above. A **demo or live** account has no pending-order
> support in the broker seam yet, so the execution bridge **rejects** such a signal
> (`strategy.trade_rejected` with `reason: unsupported_order_type`) instead of turning it
> into a market fill at the wrong price. Use MARKET entries on demo/live until that
> lands; a strategy that hard-depends on limit entries will show the rejection in the
> cockpit and in its own `on_position_update`.

---

## 2. Folder structure

### 2.1 Template structure

```
desk/strategies/<name>/
├── module.json                    ← metadata + interface_version + shared_library_deps
├── default_config.json            ← bucket A locked + bucket B defaults
├── README.md                      ← quick reference (root)
├── strategy.py                    ← main class implementing the interface
├── signal/
│   ├── __init__.py
│   └── (signal-specific scripts)  ← strategy-specific signal logic NOT in shared
├── execution/
│   ├── __init__.py
│   └── (strat-specific execution helpers, if needed)
├── tests/
│   ├── test_signals.py
│   ├── test_state_serialization.py
│   ├── test_interface.py
│   ├── test_integration.py
│   ├── test_config.py
│   └── test_edge_cases.py
│   └── test_claude_disabled_mode.py  (only if claude_consults declared)
└── docs/
    ├── BACKTEST_RESULTS.md         ← validation summary
    ├── DEPLOYMENT_NOTES.md         ← live deployment guide
    └── SKILL.md                    ← Claude consult context
```

Optional extras allowed: CHANGELOG.md, ROADMAP.md, ALERTS.md, RESEARCH_NOTES.md.

### 2.2 Worked reference: dummy_strategy fixture

`desk/code/tests/fixtures/dummy_strategy/` is the canonical minimal v2 example. Continuously validated against the live ABC contract. Mirror its file layout + interface shape when porting.

### 2.3 Shared library

For patterns used across multiple strategies (BOS, FVG, sweep, ATR, etc.): see `SHARED_LIBRARY_GUIDE.md`. Strategy imports helpers via `from strategies._shared.<helper> import ...` and pins minimum versions in `module.json.shared_library_deps`.

**Decision**: shared is a **central Python package**, not bundled per-instance. Clone-instance does NOT copy shared. See `SHARED_LIBRARY_GUIDE.md` §2.

### 2.4 Instance structure (clone)

```
<db root>/instances/<name>.<magic>.<account>.<run>/
├── strategy.py                    ← copy of template (NOT symlink)
├── (signal/ + execution/ copied — but NOT _shared, which stays central)
├── config.json                    ← per-instance with bucket B overrides
├── state.json                     ← runtime state (live brain)
├── state.prev.json                ← previous state as fallback (atomic write pattern)
├── logs/
└── journal.json                   ← strategy-local trade journal mirror
```

Copy (not symlink) of `strategy.py` = real isolation per instance. `config.json` has `template_version` field for drift detection.

### 2.5 Importing a template folder into a running platform

**Where templates live**: `desk/strategies/<name>/` — one folder per template, and the folder name is *not* the strategy id (that is `module.json.name`). The cockpit shows the exact absolute path: **Strategies → Strategy templates → path**. If a folder is not in that directory, the platform cannot see it.

To import:

1. Copy the template folder (with `module.json`, `default_config.json`, `strategy.py`, and any `vendor/` + `signal/` + `execution/` it needs) into the folder the cockpit shows.
2. Press **Rescan folder** in the same panel. The running brain re-reads the directory, re-registers what loads, and answers with which ids were `added` and which folders were `problems` — no restart, no lost instances.
3. Spawn it from the same page. Strategies appear in **Strategies → Spawn instance** as soon as the rescan reports them loaded.

A folder that does not appear is never silent: the panel and the brain log both name it and the reason (bad JSON, invalid schema, unknown interface version). Fix the file and press **Rescan folder** again — a repaired template shows up without touching the brain.

Analytics only describes **deployed instances with closed trades**. A template you imported but never spawned is not an Analytics row; the empty table tells you how many templates are ready and that spawning is the next step.

---

## 3. module.json + default_config.json

### 3.1 module.json schema

```json
{
  "name": "sol-liquidity-sweep-reversion",
  "magic": 1701,
  "template_version": "1.0.0",
  "interface_version": 2,
  "description": "V17 SOL Liquidity Sweep Reversion — wick-beyond-swing + FVG + 5M BOS reversal",
  "instruments": ["SOLUSD"],
  "timeframes": ["5min", "1h", "4h", "1d"],
  "asset_class": "crypto",
  "strategy_type": "reversal",
  "deployment_mode": "single_instrument",
  "validation": {
    "method": "is_oos_5y",
    "is_oos_split": "75/25 chronological",
    "is_avg_r": 0.678,
    "oos_avg_r": 0.883,
    "rolling_6mo_positive_pct": 0.87,
    "research_path": "research/sol_liquidity_sweep_reversion/"
  },
  "shared_library_deps": [
    {"module": "swing_tracker",       "min_version": "1.0.0"},
    {"module": "bos_detector",        "min_version": "1.0.0"},
    {"module": "fvg_detector",        "min_version": "1.0.0"},
    {"module": "liquidity_sweep_detector", "min_version": "1.0.0"},
    {"module": "htf_bias_calculator", "min_version": "1.0.0"},
    {"module": "atr_helper",          "min_version": "1.0.0"},
    {"module": "partial_exit_helper", "min_version": "1.0.0"},
    {"module": "risk_calculator",     "min_version": "1.0.0"}
  ],
  "supported_account_types": ["paper", "demo", "live"],
  "min_account_balance_usd": 1000
}
```

**Required fields**: `name`, `magic`, `template_version`, `interface_version`, `description`, `instruments[]`, `timeframes[]`, `deployment_mode`, `supported_account_types[]`.

**`interface_version`** checked at platform load. Mismatch = strategy refuse to start.

**`shared_library_deps`** validated by TemplateLoader against `_shared/_version.py::SHARED_LIBRARY_VERSIONS`. Missing helper or version-too-old → refuse to load. See `SHARED_LIBRARY_GUIDE.md` §4.

**`validation`** block supports multiple methods:
- `method: "walk_forward"` with `folds_passed` — legacy / multi-fold strats
- `method: "is_oos_5y"` with `is_avg_r`, `oos_avg_r`, `rolling_6mo_positive_pct` — current research V2 methodology
- Both accepted; choose what matches your research process.

### 3.2 Deployment modes

| Mode | What | For |
|---|---|---|
| `single_instrument` | Strategy handles 1 fixed instrument | 1701 (V17 SOL), 1003 (XAU pyramid), etc. |
| `instance_per_instrument` | 1 instance per instrument, shared code | 1010 (XAU + ETH separate instances) |
| `multi_instrument` | 1 instance covers all instruments, cross-asset logic | Future strats only |

### 3.3 default_config.json schema

```json
{
  "schema_version": 1,

  "bucket_a_locked": {
    "_comment": "NOT overrideable — hard-coded in strategy.py. Listed here for doc + test validation.",
    "signal_logic": "LIQUIDITY_SWEEP_FVG_BOS",
    "htf_bias_mode": "allow_flat",
    "sweep_min_wick_atr": 0.3,
    "fvg_min_overlap_pct": 0.5,
    "bos_swing_window": 5,
    "news_sensitivity": {
      "enabled": true,
      "restricted_events": ["FOMC", "CPI", "NFP", "ECB", "BoE", "BoJ"],
      "closing_only_window_min": 70,
      "force_close_window_min": 70,
      "resume_after_min": 30
    }
  },

  "bucket_b_overrideable": {
    "_comment": "Default values. Per-instance overrides via instance_overrides table in platform.db.",
    "risk_per_trade_pct": 1.0,
    "max_trades_per_day": 5,
    "loss_cap_r": -1.5,
    "skip_hours_utc": [6, 12, 23],
    "max_bars_in_trade": 24,
    "max_spread_pips": 5.0,
    "partial_fraction_at_tp1": 0.5,
    "be_move_after_partial": true
  },

  "claude_consults": {
    "pre_trade": {
      "enabled": false,
      "timeout_seconds": 5.0,
      "on_timeout": "approve",
      "on_error": "approve",
      "cache_ttl_seconds": 3600
    },
    "active_trade": {
      "enabled": false,
      "timeout_seconds": 5.0,
      "on_timeout": "approve",
      "on_error": "approve",
      "cache_ttl_seconds": 3600
    }
  }
}
```

The only top-level keys the schema accepts are `schema_version`, `bucket_a_locked`,
`bucket_b_overrideable`, `claude_consults` and `template_extras` — a typo anywhere else
is a load error rather than a silently ignored setting.

`template_extras` is the sanctioned place for a template's **own** config block: a mode
selector or overlay that is neither a bucket-A constant nor a bucket-B knob. It is
copied verbatim to the top level of the instance `config.json`, so `strategy.py` reads
it like any other key:

```json
  "template_extras": {
    "_comment": "optional, documentation only — not copied",
    "regime_filter": { "mode": "off" }
  }
```

```python
# strategy.py
mode = (self.config.get("template_extras") or {}).get("regime_filter", {}).get("mode", "off")
```

It may not define a reserved key (`schema_version`, `bucket_a_locked`,
`bucket_b_overrideable`, `claude_consults`, `_meta`) — that is rejected at spawn with
`InstanceSpawnError` instead of producing an instance whose config means two things.

### 3.4 Bucket A vs B distinction

**Bucket A — module-level locked (no override possible)**:
- Signal generation logic / detection thresholds
- HTF bias mode (changes strategy identity, not parameters)
- News sensitivity rules (FTMO compliance non-negotiable)
- Filter / gate algorithms

**Bucket B — module default + per-instance override allowed**:
- Risk per trade %
- Stop / target multipliers
- Time-of-day filters (skip_hours_utc may differ per broker due to spread)
- Max trades per day
- Loss cap R (within strategy author's recommended range)
- Hot-reloadable via `strategy.update_config(diff)` at runtime

### 3.5 Validation flow

```
Template load:
  → validate module.json schema (required fields, interface_version=2)
  → validate shared_library_deps versions against SHARED_LIBRARY_VERSIONS registry
  → validate default_config.json schema (schema_version=1)

Instance spawn:
  → load default_config
  → load instance_overrides from platform.db
  → for each override key:
      if key in bucket_a_locked → REFUSE + log error
      if key in bucket_b_overrideable → apply override
  → result = effective config for this instance
```

### 3.6 Who calls TemplateLoader

`TemplateLoader.load(template_path)` in `modules/strategy_harness/loader.py` is the entry point producing a callable Strategy class from a template directory. **Invoked by `OrchestratorWinglet` on every `strategy.spawn_request` bus event** (SpawnConfig.template_dirs maps strategy_id → template_path).

For local validation before orchestrator sees template:

```python
from modules.strategy_harness import TemplateLoader
from pathlib import Path

loader = TemplateLoader()
strategy_cls = loader.load(Path("desk/strategies/sol-liquidity-sweep-reversion"))
# strategy_cls is your StrategyBase subclass, ready to instantiate.
```

---

## 4. strategy.py — interface contract

### 4.1 7-method interface (mandatory) + on_position_update

```python
from modules.strategy_harness import StrategyBase, AccountHandle
from modules.strategy_harness.account_handle import (
    CloseEvent,
    FillEvent,
    ModifyAckEvent,
    PartialCloseEvent,
    PositionUpdateEvent,
    RejectedSignal,
)
from modules.candle_importer.models import Bar


class MyStrategy(StrategyBase):
    """One-line description of the strategy."""

    name = "my-strategy"
    magic = 1234
    template_version = "1.0.0"

    def init(self) -> bool:
        """Read config, initialize state. Called once at spawn."""
        self.state = {
            "pending": False,
            "pending_ticket": None,
            "open_ticket": None,
            "partial_taken": False,
            "be_moved": False,
            "last_action": "init",
        }
        return True

    def start(self, account_handle: AccountHandle) -> bool:
        """Connect to account handle. Ready to receive candles after this."""
        self.account = account_handle
        return True

    def stop(self) -> bool:
        """Clean shutdown — save state, do NOT auto-close positions."""
        return True

    def kill(self) -> bool:
        """EMERGENCY: close all positions immediately."""
        if self.state.get("open_ticket"):
            self.account.close_position(self.state["open_ticket"], reason="kill")
        return True

    def heartbeat(self) -> dict:
        """Rich health JSON published every 30s."""
        return {
            "status": "running",
            "open_positions_count": 1 if self.state.get("open_ticket") else 0,
            "last_action": self.state.get("last_action"),
            "extra": {},
        }

    def get_state(self) -> dict:
        """Full state dict for save_state_atomic. Must be JSON-serializable."""
        return dict(self.state)

    def update_config(self, diff: dict) -> bool:
        """Hot-reload bucket B params. Reject bucket A changes."""
        bucket_a_keys = {"signal_logic", "htf_bias_mode", "sweep_min_wick_atr", "..."}
        for k in diff:
            if k in bucket_a_keys:
                return False  # Reject bucket A override
            self.config["bucket_b_overrideable"][k] = diff[k]
        return True

    # REQUIRED in v2 — strategies that omit this raise TypeError at construction
    def on_position_update(self, event: PositionUpdateEvent) -> None:
        """Dispatch FillEvent / CloseEvent / PartialCloseEvent / ModifyAckEvent / RejectedSignal.
        See PLATFORM_PRIMITIVES.md §4 for canonical dispatch pattern.
        """
        ...

    # OPTIONAL hooks — default no-ops
    def on_candle(self, candle: Bar) -> None:
        """Signal detection + decision on bar close."""

    def on_news_event(self, event) -> None:
        """Informational — platform handles the auto-close. See PLATFORM_PRIMITIVES.md §5.1."""

    def on_crisis(self, mode: str) -> None:
        """Default: calls kill() on kill_all."""
```

### 4.2 Event dispatch + bus integration

For full details on AccountHandle methods (place_order, close_position, modify_position, etc.), event payloads, news handling, time-in-trade enforcement, spread/margin checks, Claude consults — **see `PLATFORM_PRIMITIVES.md`**.

Key invariants to remember when writing the strategy:

- `place_order` returns `PendingFill` synchronously; actual `FillEvent` arrives via `on_position_update`. Set `state["pending"] = True` BEFORE calling place_order (handles synchronous mock dispatches in tests).
- `close_position(ticket, reason, fraction)` returns `PendingFill`; outcome arrives as `CloseEvent` (fraction=1.0) or `PartialCloseEvent` (<1.0) via `on_position_update`.
- `modify_position(ticket, stop_price, target_price, reason)` returns `PendingFill`; `ModifyAckEvent` follows.
- On `PartialCloseEvent`: do NOT pop `open_ticket` from state. Use `partial_taken: bool` flag.
- On `CloseEvent`: pop `open_ticket` + reset per-ticket booleans.
- On `RejectedSignal`: clear `pending` flag, optionally retry later.

### 4.3 Pending-state shape: single-leg vs. pyramiding

**Single-leg strategies** (one in-flight order at a time): use `pending: bool` + `pending_ticket: int | None`. See dummy_strategy fixture for canonical pattern.

**Pyramiding strategies** (multiple concurrent legs): use `pending_set: set[int]` + `open_tickets: list[int]`. The set holds ticket_ids awaiting fill; list holds confirmed open legs in order.

```python
def init(self) -> bool:
    self.state = {
        "candles_seen": 0,
        "pending_set": set(),  # set[int] — tickets awaiting fill
        "open_tickets": [],  # list[int] — confirmed open legs in order
        "last_action": "init",
    }
    return True


def on_candle(self, candle: Bar) -> None:
    for leg in self._pyramid_legs(candle):
        pending = self.account.place_order(leg.order)
        self.state["pending_set"].add(pending.ticket_id)
    self.state["last_action"] = f"pyramid_submitted_{len(self.state['pending_set'])}"


def on_position_update(self, event):
    if isinstance(event, FillEvent):
        if event.ticket_id in self.state["pending_set"]:
            self.state["pending_set"].discard(event.ticket_id)
            self.state["open_tickets"].append(event.ticket_id)
    elif isinstance(event, CloseEvent):
        if event.ticket_id in self.state["open_tickets"]:
            self.state["open_tickets"].remove(event.ticket_id)
    elif isinstance(event, RejectedSignal):
        self.state["pending_set"].discard(event.ticket_id)
```

**State serialization gotcha**: `set` is not JSON-serializable. Override `get_state()` to convert:

```python
def get_state(self) -> dict:
    out = dict(self.state)
    out["pending_set"] = sorted(self.state["pending_set"])  # list[int] for JSON
    return out
```

Convert back on rehydrate (orchestrator calls `state.update(restored)` post-init):

```python
def init(self) -> bool:
    self.state = {... "pending_set": set(), ...}
    return True
```

Tests for pyramiding strategies MUST drive **multiple concurrent FillEvents** to assert the set-based pattern survives. Single-fill tests don't catch the bool-collapse bug.

### 4.4 Critical rule: NEVER call `time.time()` or `datetime.now()` directly

Strategy must use event timestamps for all time-based logic. For backtest replay-safety:

```python
def on_candle(self, candle):
    now = candle.close_time  # ✅ deterministic
    # NOT: now = datetime.now()  # ❌ breaks backtest replay

    if now - self.last_signal_time > timedelta(hours=6):
        ...
```

Linter rule enforced; tests catch violations.

### 4.5 Lifecycle hooks summary

| Hook | When fired | Default |
|---|---|---|
| `init()` | Once at spawn | Must be implemented |
| `start(handle)` | After init, before any other event | Must be implemented |
| `stop()` | On stop_request / pause_request | Save state |
| `kill()` | On crisis kill / emergency | Close all positions |
| `heartbeat()` | Every 30s | Return health dict |
| `get_state()` | Periodic + before stop | Return JSON-serializable dict |
| `update_config(diff)` | On config.update bus event | Apply bucket B overrides |
| `on_candle(bar)` | Per bar of declared instrument + timeframe | No-op (override if signal logic) |
| `on_position_update(event)` | Per trade event | **REQUIRED override** — see PLATFORM_PRIMITIVES §4 |
| `on_news_event(event)` | T-70min restricted news (informational) | No-op |
| `on_crisis(mode)` | crisis.kill_all etc. | Calls kill() |

---

## 5. Tests requirements (mandatory)

### 5.1 Six required test categories

```
desk/strategies/<name>/tests/
├── test_signals.py              ← signal correctness on fixed candle fixtures
├── test_state_serialization.py  ← save → reload → assert equal roundtrip
├── test_interface.py            ← 7-method contract + on_position_update compliance
├── test_integration.py          ← full lifecycle on synthetic stream
├── test_config.py               ← config schema + bucket A/B validation
└── test_edge_cases.py           ← news events, crisis, time stop, reconnect
```

### 5.2 Seventh test (if Claude consults declared)

```
└── test_claude_disabled_mode.py  ← only required if claude_consults.*.enabled: true anywhere
```

Strategy runs to completion with all Claude consults disabled (`claude_enabled: false` override). Falls back to deterministic rules. No `claude_admin.consult.*` topics published. Required gate test for future Claude integration; placeholder file even if never used.

### 5.3 Per category coverage

**test_signals.py** — Signal correctness with fixed candle fixtures, edge cases (doji's, gaps), negative cases (no signal when shouldn't fire).

**test_state_serialization.py** — Save → reload → assert equal roundtrip. Crash recovery simulation. Schema version migration forward compat.

**test_interface.py** — All 7 methods exist with correct signatures. `on_position_update` is implemented. `update_config` rejects bucket A keys, accepts bucket B. `kill()` closes positions via mock account.

**test_integration.py** — Full lifecycle on ~1000 synthetic candles with MockAccountHandle (or FakeV2Handle). Run without exceptions. State.json valid after run. Journal entries created.

**test_config.py** — module.json + default_config.json schema valid. Bucket A locked keys MATCH what strategy.py uses (introspection). Required docs present.

**test_edge_cases.py** — News event during open trade → platform auto-close (strategy verifies state cleared in on_position_update(CloseEvent)). Crisis kill_all → positions closed. Heartbeat keeps coming during long compute. Reconnect after disconnect: state preserved. Time-in-trade max → auto-close.

### 5.4 Reference test patterns

Two canonical sources, continuously validated by platform test suite:

- **`desk/code/tests/fixtures/dummy_strategy/`** — the v2-compliant minimal strategy. Use as structural template for `strategy.py`, `module.json`, `default_config.json`.
- **`desk/code/tests/modules/strategy_harness/test_interface_v2.py`** — uses `FakeV2Handle` (a `place_order`-publishing, FillEvent-firing test double). When writing your own `test_signals.py` / `test_integration.py`, copy `FakeV2Handle` pattern rather than rolling your own AccountHandle mock.

### 5.5 Minimal test stencils

```python
# tests/test_signals.py
from datetime import UTC, datetime
from modules.candle_importer.models import Bar, Timeframe
from desk.strategies.<your_strategy>.strategy import <YourStrategy>
from tests.modules.strategy_harness.test_interface_v2 import FakeV2Handle


def _bar(close: float, minute: int = 0) -> Bar:
    return Bar(
        symbol="SOLUSD", timeframe=Timeframe.M5,
        open_time_utc=datetime(2026, 5, 18, 10, minute, tzinfo=UTC),
        open=close - 0.05, high=close + 0.10, low=close - 0.10,
        close=close, volume=100.0, source="test",
    )

def test_signal_fires_on_<condition>(tmp_path):
    s = <YourStrategy>(instance_path=tmp_path)
    s.init(); s.start(FakeV2Handle())
    for c, m in [(100.00, 0), (100.20, 5), (100.50, 10)]:
        s.on_candle(_bar(c, m))
    assert s.state.get("pending_ticket") is not None or s.state.get("open_ticket")
```

```python
# tests/test_state_serialization.py
from modules.strategy_harness import load_state_with_fallback, save_state_atomic

def test_state_round_trip(tmp_path):
    s = <YourStrategy>(instance_path=tmp_path)
    s.init(); s.start(FakeV2Handle())
    snapshot = s.get_state()
    p = tmp_path / "state.json"
    save_state_atomic(snapshot, p)
    loaded = load_state_with_fallback(p)
    assert loaded == snapshot
```

```python
# tests/test_interface.py
import pytest

def test_implements_v2_contract(tmp_path):
    s = <YourStrategy>(instance_path=tmp_path)
    for m in ("init", "start", "stop", "kill", "heartbeat", "get_state",
              "update_config", "on_position_update"):
        assert callable(getattr(s, m)), f"missing v2 method: {m}"

def test_update_config_rejects_bucket_a(tmp_path):
    s = <YourStrategy>(instance_path=tmp_path); s.init()
    assert s.update_config({"<bucket_a_key>": "anything"}) is False
```

```python
# tests/test_integration.py
def test_lifecycle_no_exceptions(tmp_path, synthetic_candles):
    s = <YourStrategy>(instance_path=tmp_path)
    s.init(); s.start(FakeV2Handle())
    for bar in synthetic_candles:
        s.on_candle(bar)
    state = s.get_state()
    assert state["last_action"] != "init"
    s.stop()
```

```python
# tests/test_config.py
import json
from pathlib import Path

STRATEGY_ROOT = Path(__file__).resolve().parents[1]

def test_module_json_schema():
    m = json.loads((STRATEGY_ROOT / "module.json").read_text())
    assert m["interface_version"] == 2
    assert isinstance(m["magic"], int) and m["magic"] > 0
    assert "name" in m and "template_version" in m

def test_bucket_a_keys_match_strategy(tmp_path):
    cfg = json.loads((STRATEGY_ROOT / "default_config.json").read_text())
    s = <YourStrategy>(instance_path=tmp_path)
    s.init()
    for k in cfg["bucket_a_locked"]:
        if k == "_comment": continue
        assert k in s.config["bucket_a_locked"]
```

```python
# tests/test_edge_cases.py
def test_news_event_state_reset(tmp_path):
    """Strategy receives on_news_event (informational); platform auto-closes; strategy state reflects via on_position_update(CloseEvent)."""
    s = <YourStrategy>(instance_path=tmp_path)
    h = FakeV2Handle()
    s.init(); s.start(h)
    # ... drive setup that opens a position ...
    # Simulate news event firing
    s.on_news_event(news_event_payload)
    # Simulate platform auto-close
    s.on_position_update(CloseEvent(..., exit_reason="news_force_close"))
    assert s.state.get("open_ticket") is None

def test_crisis_kill_closes_positions(tmp_path):
    s = <YourStrategy>(instance_path=tmp_path)
    h = FakeV2Handle()
    s.init(); s.start(h)
    # ... open position ...
    s.on_crisis("kill_all")
    assert s.state.get("open_ticket") is None
```

```python
# tests/test_claude_disabled_mode.py (only if Claude consults declared)
def test_runs_without_claude_consults(tmp_path):
    s = <YourStrategy>(instance_path=tmp_path)
    s.config["claude_consults"]["pre_trade"]["enabled"] = False
    s.init(); s.start(FakeV2Handle())
    # In disabled mode self.claude_consult(setup) returns
    # ConsultDecision(approved=True, source="fallback_disabled") in <1ms with
    # no subprocess / cache I/O. Strategy code may keep the call site — the
    # disabled path is the deterministic fallback. What this test asserts
    # is that the strategy reaches a normal signal/exit cycle without any
    # ConsultDecision.source == "claude" results. Easy assert:
    #   - no `claude_admin.consult.*` topics published
    #   - all consult calls return source="fallback_disabled"
```

### 5.6 CI gate for `ready` status

```
desk-cli register-template <strategy-name>:
  1. Validate module.json schema
  2. Validate default_config.json schema
  3. Validate shared_library_deps against SHARED_LIBRARY_VERSIONS
  4. Run pytest on tests/ folder
  5. If all pass → status = "ready" (clonable)
  6. If any fail → status = "draft" (cannot clone)
```

### 5.7 Test execution budget

- Per strategy: < 60 seconds for all tests
- Fast iteration during development
- Fixtures small + focused
- Mocks instead of real broker connections
- Reconciliation tests (versus research-side equivalents) are encouraged for V2 strategies

---

## 6. Documentation requirements (mandatory)

### 6.1 Four required docs

```
desk/strategies/<name>/
├── README.md                     ← root, quick reference
└── docs/
    ├── BACKTEST_RESULTS.md       ← validation summary
    ├── DEPLOYMENT_NOTES.md       ← live deployment guide
    └── SKILL.md                  ← Claude consult context
```

### 6.2 README.md (in strategy root)

Quick reference:
- What does this strat do? (1-2 sentences)
- Validation summary (table: avg R, OOS, DD, rolling stability)
- Status (draft / ready / deprecated / archived)
- Quick links to BACKTEST + DEPLOYMENT + SKILL
- Owner

### 6.3 docs/BACKTEST_RESULTS.md

- Validation method (walk-forward or IS/OOS 75/25 chronological)
- Sample size (n_IS, n_OOS)
- Key metrics: avg R, win rate, max DD, Sharpe-ish, rolling 6mo positive %
- IS vs OOS gap (overfit indicator)
- Cost stress curve (edge survives to X bps)
- Cross-asset validation (which assets, which fail)
- Date validated + research folder source
- Statistical caveats (small N_OOS, single outlier dependency, regime caveats)

Can import wholesale from research-side `STRATEGY_FINAL.md` for the strategy.

### 6.4 docs/DEPLOYMENT_NOTES.md

- FTMO compliance considerations
- News sensitivity (which events trigger closing-only / force-close)
- Kill switch thresholds (concrete numbers for DD / WR / R-decay triggers)
- Spread requirements (max acceptable per instrument)
- Account type constraints (paper / demo / live)
- Resource estimates (RAM / CPU)
- Known failure modes
- Pre-deployment checklist

### 6.5 docs/SKILL.md — Claude consult context

- Thesis (why does strategy work)
- Mechanics (entry / add / exit rules, plain language)
- Expected behavior in regimes (trend up / down / chop)
- Red flags (when is something suspicious)
- Decision authority (what MAY Claude override)
- Conservative bias
- Format: clear sections, no fluff — optimized for Claude consumption

Required even if Claude consults disabled — placeholder is fine.

### 6.6 Validation via test_config.py

`test_config.py` verifies:
- All 4 docs exist
- README.md has sections: thesis, validation, links
- BACKTEST_RESULTS has sections: method, metrics, sample_size, dates
- DEPLOYMENT_NOTES has sections: kill_switches, news_handling, account_types
- SKILL has sections: thesis, mechanics, decision_authority

Content quality is reviewer responsibility. Structure check prevents missing-section bugs.

### 6.7 Optional extras

`CHANGELOG.md`, `ROADMAP.md`, `ALERTS.md`, `RESEARCH_NOTES.md` — allowed, not required. Templates may have extra docs if useful.

---

## 7. Versioning + lifecycle

### 7.1 Semver scheme

`MAJOR.MINOR.PATCH`

| Bump | What changes | Example |
|---|---|---|
| **MAJOR** | Breaking change — interface, signal logic rewrite | `signal_logic: BOS_5_BAR → BOS_10_BAR` |
| **MINOR** | Backward-compatible feature | New optional Claude consult hook, new bucket B param |
| **PATCH** | Bug fix, no behavior change | Typo, performance, comment |

### 7.2 Lifecycle states (in `platform.db.strategies.status`)

| State | What |
|---|---|
| `draft` | Tests don't pass, NOT clonable |
| `ready` | All tests pass, docs complete, clonable |
| `deprecated` | No new instances, existing run-out |
| `archived` | Moved to `strategies/_archive/` |

### 7.3 Update behavior per bump type

| Change | Existing instance behavior |
|---|---|
| **PATCH bump** | Auto-eligible for update (no logic change). Manual approve via UI. |
| **MINOR bump** | Manual approve per instance. Tests rerun. |
| **MAJOR bump** | NOT auto-update. Manual rebuild via clone-instance with new version. |

### 7.4 Update flow per instance (PATCH/MINOR)

```
desk-cli update-instance <name> --to <version>
  ↓
1. Stop instance (graceful: closing-only mode, wait for positions)
2. Backup state.json + recent journal
3. Re-clone strategy.py + dependencies from new template version
4. Update instance config.json template_version
5. Run integration test against new setup
6. If pass → restart
7. If fail → rollback files, alert
```

### 7.5 Deprecation flow

```
desk-cli deprecate-template <name>
  ↓
1. Set status = deprecated
2. Block new instance creation
3. Existing instances warn user, keep running
4. After all stopped: move to strategies/_archive/<name>_v<version>/
```

### 7.6 Archive folder

```
desk/strategies/
├── sol-liquidity-sweep-reversion/      ← active
├── _shared/                            ← shared library
└── _archive/                           ← deprecated templates
    ├── audusd-asia_v1.0.0/             ← preserved for reference (originally pilot, scrapped 2026-05-18)
    └── ...
```

Archived = read-only, not clonable, available for reference + rollback + audit compliance.

---

## 8. Multi-instrument strategies

### 8.1 Default = `instance_per_instrument`

For strategies that handle multiple instruments without cross-instrument decision logic: split into 1 instance per instrument.

Naming convention with instrument suffix in run-id:

```
<db root>/instances/
├── multi-tf-fvg.1010.demo3.run1.XAU/
├── multi-tf-fvg.1010.demo3.run1.ETH/
```

Each instance has its own state.json, journal, config, log. Strategy code is the same template; instrument selection comes from instance config.

### 8.2 `multi_instrument` mode (cross-asset logic)

Reserved for future strats that need to make decisions based on multiple instruments simultaneously (e.g. correlation arbitrage). Single instance covers all instruments.

Bucket A field `instruments` declares the multi-set; on_candle dispatches based on `bar.symbol`.

---

## 9. Cross-references

| Need to know about | Look at |
|---|---|
| What platform offers (order types, events, news, time/spread/margin, Claude, lifecycle) | `PLATFORM_PRIMITIVES.md` |
| Helpers in `_shared/` (BOS, FVG, sweep, ATR, partial exits, etc.) + versioning | `SHARED_LIBRARY_GUIDE.md` |
| Bus topic catalog | `BUS_TOPICS.md` |
| Database schemas | `DATABASE.md` |
| Log retention + audit chain | `DATABASE.md` (logs.db) |
| Processes and module responsibilities | `ARCHITECTURE.md` |
| Reference strategy templates | `desk/strategies/` (see `docs/strategies.md`) |

---

## Appendix — how this doc is split

Platform behaviour lives in the reference docs, not here:

- **`PLATFORM_PRIMITIVES.md`** — bus integration, news, time-in-trade, spread, margin, Claude consults, lifecycle, state, quotes, cost model
- **`SHARED_LIBRARY_GUIDE.md`** — shared library architecture, versioning, helper catalog
- Cross-cutting concerns (logging, audit chain, caching, DB schema patterns) → `DATABASE.md`

This doc focuses purely on strategy author concerns: file structure, interface contract, tests, docs, versioning, multi-instrument modes.
