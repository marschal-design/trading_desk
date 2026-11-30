# Shared Library Guide — `desk/strategies/_shared/`

**Last updated**: 2026-05-18
**Document version**: 1.3 (library has 22 helpers)
**Purpose**: Reference for the centralized helper library that all strategies can import. Covers what's in it, how versioning works, how strategies pin dependencies, and how to write a new helper.
**Related docs**: `STRATEGY_TEMPLATE_GUIDE.md` (template structure), `PLATFORM_PRIMITIVES.md` (what platform offers)

---

## 1. What is `_shared/` and what is NOT

### Is

A central Python package living at `desk/strategies/_shared/` containing **reusable building blocks** that strategies import:
- **Detectors**: pattern recognition (BOS, FVG, OB, sweeps, divergence)
- **Filters**: gate decisions (HTF bias, session, ADX strength, killzone)
- **Indicators**: calculations (ATR, anchored VWAP, volume profile, RSI)
- **Helpers**: cross-cutting utilities (risk calc, trailing stops, partial exits, pyramid mechanics)
- **Utilities**: low-level support (bar utils, timeframe utils, candle pattern utils)

Strategies import these via standard Python:

```python
from strategies._shared.bos_detector import detect_bos
from strategies._shared.fvg_detector import detect_fvg_zones
from strategies._shared.risk_calculator import compute_lots_for_risk
```

### Is NOT

- **Not platform primitives** — those live in `modules/` and strategies talk to them via `AccountHandle`. Shared is **strategy-side helpers**, not platform plumbing.
- **Not strategy templates** — those live at `desk/strategies/<name>/`. Shared is the toolbox, templates are the projects using it.
- **Not research code** — `research/_shared/` is separate (backtest framework, FLB linter, etc.). The two share concepts (some detectors are similar) but `_shared/` here is platform-runtime quality (typed, tested, versioned, no notebooks).
- **Not duplicated per instance** — at clone-instance time, ONLY `strategy.py` + `config.json` + `state.json` get per-instance copies. Shared is imported as a Python package; one source of truth.

---

## 2. Architecture decision: central package (not bundled)

**Decision** (2026-05-18, Phase 7 prep Q4): central Python package, not per-instance copy.

**Why**:
- Single source of truth — bug fix in shared = one update, automatic for all dependents
- Standard Python import semantics (no relative-path hell across instance folders)
- Versioning per helper is still possible via `__version__` metadata
- Process isolation between instances stays via winglet subprocess boundary (not via code copies)
- Diskspace + git diff noise minimized

**Trade-off accepted**: instance is not 100% self-contained — if `_shared/` is missing, strategies break. Mitigation: shared lives in the same `desk/` tree that's backed up together with strategies. No real-world scenario where you have `desk/strategies/sol-liquidity-sweep-reversion/` without `desk/strategies/_shared/`.

---

## 3. Folder structure

```
desk/strategies/_shared/
├── __init__.py                       # re-exports SHARED_LIBRARY_VERSIONS + validators
├── _version.py                       # SHARED_LIBRARY_VERSIONS dict (canonical version registry)
├── _versioning.py                    # validate_min_versions(deps) helper + parse_semver
│
├── bar_utils/                        # one subdirectory per helper
│   ├── __init__.py                   # re-exports + __version__
│   └── core.py                       # implementation
│
├── timeframe_utils/
│   ├── __init__.py
│   └── core.py
│
├── risk_calculator/
│   ├── __init__.py
│   └── core.py                       # compute_lots_for_risk + compute_margin_required (single file; split if file grows >300 lines)
│
├── candle_pattern_utils/
│   ├── __init__.py
│   └── core.py
│
├── atr_helper/
│   ├── __init__.py
│   └── core.py
│
├── ... (other helpers as built — see §6 catalog)
│
└── _archive/                         # deprecated helper versions, kept for audit + rollback
    └── ...

desk/code/tests/strategies/_shared/   # tests live HERE, not under the helper subdir
├── __init__.py
├── conftest.py                       # shared fixtures (make_bar, make_bars_sequence)
├── test_versioning.py                # tests for _version + _versioning + registry consistency
├── bar_utils/
│   ├── __init__.py
│   └── test_bar_utils.py
├── timeframe_utils/
│   ├── __init__.py
│   └── test_timeframe_utils.py
├── candle_pattern_utils/
│   ├── __init__.py
│   └── test_candle_pattern_utils.py
├── risk_calculator/
│   ├── __init__.py
│   └── test_risk_calculator.py
└── atr_helper/
    ├── __init__.py
    └── test_atr_helper.py
```

### Per-helper conventions

Every helper subdirectory MUST contain:
- `__init__.py` with `__version__: str` (semver) and re-exports of the public API
- `core.py` with the main implementation (additional `.py` files allowed for complex helpers)

**Tests location** (revised 2026-05-18 sub-phase 7a): tests live at
`desk/code/tests/strategies/_shared/<helper>/test_<helper>.py`, NOT inside the
helper subdir. Centralized for consistency with the rest of the project +
pytest auto-discovery via the standard `testpaths = ["tests"]` config.
Each test file gets an `__init__.py` next to it (empty) so pytest treats the
folder as a package. Shared fixtures (e.g. `make_bar`, `make_bars_sequence`)
live in `tests/strategies/_shared/conftest.py`.

`__init__.py` shape:

```python
"""bos_detector — Break of Structure detection.

Detects when price closes beyond the most recent N-bar swing high (bullish BOS)
or swing low (bearish BOS) on the given timeframe.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import detect_bos, BosResult

__all__ = ["detect_bos", "BosResult"]
```

---

## 4. Versioning

### 4.1 Semver per helper

Each helper has its own semver in `__version__`:

| Bump | When |
|---|---|
| MAJOR | Breaking change (function signature change, behavior change visible to callers) |
| MINOR | New feature / parameter (backwards compatible) |
| PATCH | Bug fix / docs / perf improvement, no behavior change |

### 4.2 Canonical version registry

`desk/strategies/_shared/_version.py` is the single source of truth:

```python
"""Canonical version registry — keep in sync with each helper's __version__.

This dict is what TemplateLoader validates against. If a helper's __version__
diverges from this dict, validation fails — CI catches the drift.
"""

SHARED_LIBRARY_VERSIONS: dict[str, str] = {
    # Utilities
    "bar_utils": "1.0.0",
    "timeframe_utils": "1.0.0",
    "candle_pattern_utils": "1.0.0",
    # Cross-cutting
    "risk_calculator": "1.0.0",
    "atr_helper": "1.0.0",
    "time_in_trade_tracker": "1.0.0",
    "correlation_check": "1.0.0",
    # Detection
    "swing_tracker": "1.0.0",
    "bos_detector": "1.0.0",
    "fvg_detector": "1.0.0",
    "liquidity_sweep_detector": "1.0.0",
    "order_block_detector": "1.0.0",
    # Filter & gate
    "htf_bias_calculator": "1.2.0",
    "killzone_filter": "1.0.0",
    "session_filter": "1.0.0",
    "adx_filter": "1.0.0",
    # Indicator
    "anchored_vwap": "1.0.0",
    "rsi_divergence_detector": "1.0.0",
    "volume_profile": "1.0.0",
    # Exit
    "partial_exit_helper": "1.0.0",
    "trailing_stop": "1.0.0",
    "pyramid_mechanics": "1.0.0",
}
```

Tests validate consistency: `tests/strategies/_shared/test_versions_consistent.py` confirms every helper's `__version__` matches `SHARED_LIBRARY_VERSIONS[name]`.

### 4.3 Strategies pin minimum versions

In `module.json`:

```json
{
  "shared_library_deps": [
    {"module": "bos_detector",        "min_version": "1.0.0"},
    {"module": "fvg_detector",        "min_version": "1.0.0"},
    {"module": "liquidity_sweep_detector", "min_version": "1.0.0"},
    {"module": "swing_tracker",       "min_version": "1.0.0"},
    {"module": "htf_bias_calculator", "min_version": "1.0.0"},
    {"module": "atr_helper",          "min_version": "1.0.0"},
    {"module": "partial_exit_helper", "min_version": "1.0.0"},
    {"module": "risk_calculator",     "min_version": "1.0.0"}
  ]
}
```

### 4.4 TemplateLoader validation flow

```python
# Pseudo-code
def load(template_path) -> StrategyClass:
    module_json = read(template_path / "module.json")
    deps = module_json.get("shared_library_deps", [])
    for dep in deps:
        actual_version = SHARED_LIBRARY_VERSIONS.get(dep["module"])
        if actual_version is None:
            raise TemplateLoadError(f"Unknown shared helper: {dep['module']}")
        if semver_lt(actual_version, dep["min_version"]):
            raise TemplateLoadError(
                f"{dep['module']} version {actual_version} < required {dep['min_version']}"
            )
    return import_strategy(template_path)
```

### 4.5 Bump workflow

When you bump a helper version (e.g. `bos_detector` 1.0.0 → 1.1.0):

1. Update `desk/strategies/_shared/bos_detector/__init__.py::__version__`
2. Update `desk/strategies/_shared/_version.py::SHARED_LIBRARY_VERSIONS["bos_detector"]`
3. Update / add tests for the new behavior
4. **Matrix-test all dependent strategies** — run their test suites with the new version
5. If MAJOR bump: update each dependent strategy's `module.json.shared_library_deps[].min_version`; bump their `template_version` (MINOR or MAJOR depending on impact)
6. Commit + push

If matrix-test fails: rollback the bump, or fix the dependent strategy in the same PR. Never bump a helper without confirming compatibility.

### 4.6 Deprecation

To deprecate a helper:
1. Mark `__version__` with a `-deprecated` suffix (e.g. `1.0.0-deprecated`)
2. Add deprecation warning in `__init__.py`
3. Migrate dependent strategies to the replacement
4. After all dependents migrated: move helper folder to `_shared/_archive/<helper>_v<version>/`
5. Remove from `SHARED_LIBRARY_VERSIONS`

Archive is read-only, kept for audit + rollback.

---

## 5. Writing a new helper

### 5.1 When to add to shared vs keep in strategy

Add to `_shared/` if:
- Two or more strategies could plausibly use it
- It's a generic pattern (BOS detection, FVG, ATR), not strategy-specific logic
- It can be tested in isolation without the strategy's context

Keep in strategy `signal/` or `execution/` subdirectory if:
- It encodes strategy-specific business logic
- It depends on strategy-specific state shape
- Only one strategy will ever use it

When in doubt: start in strategy, promote to shared when a second strategy needs it. Don't pre-emptively shared everything.

### 5.2 Checklist for a new helper

- [ ] Create subdirectory `_shared/<name>/`
- [ ] `__init__.py` with `__version__ = "1.0.0"`, public re-exports, module docstring
- [ ] `core.py` (or multiple files) with implementation
- [ ] Type hints everywhere — strict mypy / pyright would pass
- [ ] Docstring per public function (Mission, Args, Returns, Raises, Example)
- [ ] `tests/test_<name>.py` with at minimum:
  - happy path
  - edge cases (empty input, boundary conditions)
  - negative cases (invalid input → expected error)
- [ ] Add entry to `_shared/_version.py::SHARED_LIBRARY_VERSIONS`
- [ ] Add entry to this guide §6 (helper catalog) — Mission + Used-by + Usage example
- [ ] Run `pytest desk/strategies/_shared/<name>/tests/` — all green
- [ ] Run `ruff check desk/strategies/_shared/<name>/` — clean

### 5.3 Style guide

- Type hints on all public APIs
- Dataclasses (frozen=True where immutable) for return types with multiple fields
- No global mutable state
- No I/O in helper functions (no file reads, no network — strategy provides data)
- Time-safe: helpers receive timestamps as parameters; never call `time.time()` or `datetime.now()` directly (backtest replay safety)

---

## 6. Helper catalog

**Status**: this section is populated as helpers are built in Phase 7 sub-phases. Initially populated with Phase 7 plan; updated to actual specs as each sub-phase completes.

### 6.1 Utilities (foundational)

#### bar_utils

- **Mission**: low-level bar manipulation helpers
- **Public API**: `last_n_bars`, `highest_high`, `lowest_low`, `consecutive_bars_above`, `consecutive_bars_below`, `find_bar_at_or_before`
- **Used by**: all strategies
- **Status**: ✅ built v1.0.0 (sub-phase 7a, 2026-05-18) — 23 tests

#### timeframe_utils

- **Mission**: timeframe conversion + comparison + resampling
- **Public API**: `tf_to_seconds`, `tf_to_minutes`, `is_higher_tf`, `resample_bars`
- **Used by**: all multi-TF strategies
- **Status**: ✅ built v1.0.0 (sub-phase 7a, 2026-05-18) — 20 tests

#### candle_pattern_utils

- **Mission**: classical candle pattern detection
- **Public API**: `is_engulfing`, `is_pin_bar`, `is_doji`, `is_inside_bar`, `is_marubozu`
- **Used by**: ICT, mean reversion strategies
- **Status**: ✅ built v1.0.0 (sub-phase 7a, 2026-05-18) — 19 tests

### 6.2 Cross-cutting

#### risk_calculator

- **Mission**: compute lots for given risk; compute margin required
- **Public API**: `compute_lots_for_risk(*, risk_usd, sl_pips, instrument, broker, pip_value_fn, ...) -> float`, `compute_margin_required(*, lots, instrument, broker, price, leverage_fn, ...) -> float`
- **Used by**: all (replaces P4 platform gap; lives in shared)
- **Notes**: pip_value + leverage resolution via injected callable (DI for testability). Production code injects symbol-catalog lookup; tests inject mocks. Rounds lots DOWN to step (never over-risk); clamps to min/max.
- **Status**: ✅ built v1.0.0 (sub-phase 7a, 2026-05-18) — 13 tests

#### atr_helper

- **Mission**: ATR (Average True Range) with Wilder smoothing
- **Public API**: `compute_atr(bars, period=14) -> float`, `compute_atr_series(bars, period=14) -> list[float]`, `compute_true_range(prev, cur) -> float`
- **Used by**: V17 + all trend / volatility-aware strategies
- **Notes**: Wilder smoothing (RMA / SMMA). Pure functions. Warmup-period bars filled with initial ATR value (caller slices off if needed).
- **Status**: ✅ built v1.0.0 (sub-phase 7a, 2026-05-18) — 9 tests

#### time_in_trade_tracker

- **Mission**: strategy-side bar count since fill (complements platform-enforced max_bars_in_trade)
- **Public API**: `BarCountTracker(start_bar_idx)`, `tracker.bars_since(current_bar_idx) -> int`
- **Used by**: time-aware strategies that want strategy-level control
- **Status**: ✅ built v1.0.0 (sub-phase 7f, 2026-05-18)

#### correlation_check

- **Mission**: given open positions, compute pairwise correlation; flag over-exposure
- **Public API**: `correlation_score(positions, history_df)`, `is_portfolio_over_exposed(threshold=0.7)`
- **Used by**: multi-strategy portfolios
- **Status**: ✅ built v1.0.0 (sub-phase 7f, 2026-05-18)

### 6.3 Detection helpers

#### swing_tracker

- **Mission**: track rolling swing highs / lows on configurable N-bar fractal window
- **Public API**: `SwingTracker(window=5)` incremental tracker; `find_swings(bars, window=5) -> SwingSet` batch; `Swing` + `SwingSet` dataclasses
- **Used by**: V17 + BOS/sweep strategies
- **Notes**: Fractal rule — bar i is a swing high iff its high > all bars in `[i-window, i+window]` (strict). Swings confirmed only after `window` bars on both sides — incremental tracker lags by `window` bars (by design).
- **Status**: ✅ built v1.0.0 (sub-phase 7b, 2026-05-18) — 10 tests

#### bos_detector

- **Mission**: detect Break of Structure on the latest bar
- **Public API**: `detect_bos(bars, swings, direction="auto") -> BosResult | None`. Caller pre-computes swings (from swing_tracker) so detector doesn't repay scan cost.
- **Used by**: V17 (5M BOS confirmation) + 1003 (pyramid trigger) + future continuation strats
- **Notes**: Bullish = last bar's close > most recent swing high before current bar. Mirror for bearish. If multiple swings broken, picks most recent.
- **Status**: ✅ built v1.0.0 (sub-phase 7b, 2026-05-18) — 8 tests

#### fvg_detector

- **Mission**: detect Fair Value Gaps + check overlap with a target zone
- **Public API**: `detect_fvg_zones(bars) -> list[FvgZone]`, `fvg_overlaps_zone(fvg, zone_low, zone_high, min_overlap_pct=0.5) -> bool`, `FvgZone` dataclass
- **Used by**: V17 + 1009/1010/1011 + ICT strats
- **Notes**: 3-bar pattern — bullish FVG = bars[i+1].low > bars[i-1].high (gap between prev-high and next-low). Overlap measured as `overlap_height / fvg.height`.
- **Status**: ✅ built v1.0.0 (sub-phase 7b, 2026-05-18) — 11 tests

#### liquidity_sweep_detector

- **Mission**: detect wick-beyond-swing + close-back-inside on a single bar
- **Public API**: `detect_sweep(bar, swing, atr, min_wick_atr_frac=0.3) -> SweepResult | None`
- **Used by**: V17 (unique signature) + future sweep strategies
- **Notes**: ATR-scaled threshold — up sweep requires bar.high >= swing.price + 0.3×ATR AND bar.close < swing.price. Mirror for down sweep. Single-bar (no prev-bar lookahead in shared version; V17 strategy can compose with prior-bar logic if needed).
- **Status**: ✅ built v1.0.0 (sub-phase 7b, 2026-05-18) — 8 tests

#### order_block_detector

- **Mission**: ICT order block detection (last opposite-color candle before strong move)
- **Public API**: `detect_order_blocks(bars, atrs, min_displacement_atr=1.0) -> list[OrderBlock]` + `OrderBlock` dataclass. Caller pre-computes ATR series (from `atr_helper`) and passes alongside bars.
- **Used by**: future ICT continuation strats
- **Status**: ✅ built v1.0.0 (sub-phase 7f, 2026-05-18) — 5 tests

### 6.4 Filter & gate

#### htf_bias_calculator

- **Mission**: HTF trend score over N bars + decide if trade direction is permitted under one of 3 modes
- **Public API**: `compute_htf_bias(bars, lookback=20, flat_threshold=0.005, ema_period=None) -> BiasResult`, `allow_trade(bias, proposed_direction, mode, allow_flat_block_threshold=0.015) -> bool`, `BiasResult` dataclass
- **Used by**: V17 (allow_flat is the ship config, ema_period=50 + lookback=4 on H4) + future regime-aware strats
- **Computation modes**:
  - Raw (`ema_period=None`, default): direct close-to-close slope over lookback bars
  - EMA-smoothed (`ema_period=N`): slope of EMA(N) series — V17 SOL uses N=50 + lookback=4 on H4
- **Decision modes**:
  - `strict` — block when proposed direction OPPOSES a non-flat HTF (matches V17 research strategy.py:482-489)
  - `allow_flat` — V17 ship config: only block when HTF moves STRONGLY against proposed direction (>1.5% by default)
  - `disabled` — no filter
- **Status**: ✅ built v1.2.0 (sub-phase 7k.2, 2026-05-25). v1.0.0 sub-7b initial; v1.1.0 sub-7L inverted-semantics correctness fix; v1.2.0 sub-7k.2 EMA-smoothed mode for V17 reconciliation.

#### killzone_filter

- **Mission**: London / NY killzone filter (doctrine §2.3 name)
- **Public API**: `is_in_killzone(timestamp_utc, zone="london" | "ny") -> bool`
- **Used by**: 1011 + session-based strategies
- **Status**: ✅ built v1.0.0 (sub-phase 7f, 2026-05-18)

#### session_filter

- **Mission**: generalized Asia / London / NY filter with custom windows
- **Public API**: `is_in_session(timestamp_utc, session_name) -> bool`, `current_session(timestamp_utc) -> str`
- **Used by**: session-aware strats
- **Status**: ✅ built v1.0.0 (sub-phase 7f, 2026-05-18)

#### adx_filter

- **Mission**: ADX-based trend strength gate
- **Public API**: `compute_adx(bars, period=14) -> float`, `is_trending(adx_value, threshold=25) -> bool`
- **Used by**: trend strats
- **Status**: ✅ built v1.0.0 (sub-phase 7f, 2026-05-18)

### 6.5 Indicator

#### anchored_vwap

- **Mission**: multi-TF anchored VWAP (yearly, quarterly, monthly, weekly, daily)
- **Public API**: `compute_anchored_vwap(bars, anchor_timestamp_utc) -> VwapSeries`
- **Used by**: 1006 / 1007 / orderflow stack
- **Status**: ✅ built v1.0.0 (sub-phase 7f, 2026-05-18)

#### rsi_divergence_detector

- **Mission**: Wilder RSI + regular/hidden divergence detection on RSI
- **Public API**: `compute_rsi(bars, period=14) -> list[float]`, `detect_divergence(bars, rsi_series, lookback=20, kind="regular"|"hidden"|"any") -> DivergenceResult | None`, `DivergenceResult` dataclass. API split into two functions so callers can reuse the RSI series.
- **Used by**: mean reversion
- **Notes**: Pivot detection uses ±2-bar fractal rule. Caller passes pre-computed RSI series aligned to bars.
- **Status**: ✅ built v1.0.0 (sub-phase 7f, 2026-05-18) — 7 tests

#### volume_profile

- **Mission**: TPO + volume profile (POC, VAH, VAL, Initial Balance)
- **Public API**: `compute_volume_profile(bars, bin_size, value_area_pct=0.7) -> VolumeProfileResult`, `compute_initial_balance(bars_first_hour) -> tuple[float, float]`, `VolumeProfileResult` dataclass (poc, vah, val, bins)
- **Used by**: orderflow stack
- **Notes**: Volume distributed uniformly across bar high-low ranges (no tick data approximation). Float-precision: `_floor_to_bin` uses epsilon to handle `1.0 // 0.001` IEEE 754 edge cases.
- **Status**: ✅ built v1.0.0 (sub-phase 7f, 2026-05-18) — 7 tests

### 6.6 Exit helpers

#### partial_exit_helper

- **Mission**: canonical "scale out at TP1 + BE on remainder" pattern
- **Public API**: `should_take_partial(*, direction, entry_price, current_price, tp1_price, already_taken=False) -> bool`, `build_partial_exit_plan(*, direction, entry_price, fraction=0.5, be_buffer_price=0.0, ...) -> PartialExitPlan`
- **Used by**: V17 + all scale-out strategies
- **Notes**: pure compute. Strategy still calls `close_position(fraction=plan.close_fraction)` + `modify_position(stop_price=plan.modify_to_be_price)` itself — helper builds the plan, doesn't execute.
- **Status**: ✅ built v1.0.0 (sub-phase 7b, 2026-05-18) — 16 tests

#### trailing_stop

- **Mission**: ATR-trail + fixed-pip-trail + chandelier-trail variants
- **Public API**: `compute_atr_trail(direction, current_price, current_sl, atr, multiplier) -> float`, `compute_fixed_pip_trail(...)`, `compute_chandelier_trail(...)`
- **Used by**: all trailing strats (replaces P8 platform gap; lives in shared)
- **Status**: ✅ built v1.0.0 (sub-phase 7f, 2026-05-18)

#### pyramid_mechanics

- **Mission**: pyramid sizing curves + add triggers + plan validation
- **Public API**: `PyramidPlan(sizing_curve, add_triggers_r)` dataclass (validates sum=1.0 + monotonic triggers in `__post_init__`); `should_add_leg(*, plan, leg_count, current_r) -> bool`; `leg_size_for(*, plan, leg_count, total_lots) -> float`; `cumulative_size_through(plan, leg_count, total_lots) -> float`
- **Used by**: 1003 (XAU pyramid) + 1007 + future pyramid strats
- **Notes**: leg_count is 1-indexed (initial entry = leg 1). add_triggers_r has length `max_legs - 1` (no trigger for initial).
- **Status**: ✅ built v1.0.0 (sub-phase 7f, 2026-05-18) — 11 tests

---

## 7. Test discipline

Shared library = **high blast radius**. A bug in `bos_detector` affects every strategy that uses it. Tests must be paranoid:

- **Every public function** has at least one happy-path test, one edge case, one negative case
- **Fixtures**: small, focused, named — `make_bullish_bos_scenario()`, `make_ambiguous_swing_window()`
- **Reproducibility**: tests against known scenarios from `research/` strategies — same input → same output. This is how we validate the platform-side helper matches the research-side implementation.
- **No I/O in tests**: pure compute, fast (under 100ms per test)
- **Coverage**: aim for >90% line coverage per helper (`pytest --cov`)

### 7.1 Reconciliation test pattern

For V17-critical helpers: include a reconciliation test that takes a slice of historical data and validates the helper's output against the research-side equivalent:

```python
def test_bos_detector_matches_research(sol_5y_5m_bars):
    """Platform bos_detector must produce same BOS events as research/sol_liquidity_sweep_reversion/strategy.py."""
    research_events = load_research_bos_events("sol_5y_5m_bars_2024.csv")
    platform_events = [detect_bos(window) for window in rolling_windows(sol_5y_5m_bars)]
    assert events_match(research_events, platform_events, tolerance=0.001)
```

This catches drift early. V17 port (sub-phase 7k) does a full strategy-level reconciliation; per-helper reconciliation in 7b catches issues sub-helper by sub-helper.

---

## 8. Import patterns

### 8.1 In strategy.py

```python
from strategies._shared.bos_detector import detect_bos
from strategies._shared.fvg_detector import detect_fvg_zones, fvg_overlaps_zone
from strategies._shared.swing_tracker import SwingTracker
from strategies._shared.risk_calculator import compute_lots_for_risk
```

### 8.2 In tests

```python
# Strategy tests can import from shared directly
from strategies._shared.bos_detector import detect_bos

# Shared tests live within the helper folder
from .core import detect_bos  # relative import within helper
```

### 8.3 sys.path setup

`desk/strategies/` must be on the Python path. This is configured by:
- Production: `desk_run.py` adds it before spawning winglets
- Tests: `tests/conftest.py` adds it
- Development: editable install via `pip install -e .` (future improvement; not required for v1)

---

## 9. Cross-references

| Need to know about | Look at |
|---|---|
| What platform offers (place_order, etc.) | `PLATFORM_PRIMITIVES.md` |
| How to write a strategy template | `STRATEGY_TEMPLATE_GUIDE.md` |
| Why this layer exists + decision history | `ARCHITECTURE.md` |
| Research-side equivalents (for reconciliation) | `research/_shared/` and per-strategy research folders |
| Build status of helpers | `desk/CHECKLIST.md` Phase 7 section |
