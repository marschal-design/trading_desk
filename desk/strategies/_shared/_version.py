"""Canonical version registry for `strategies._shared` helpers.

This dict is the single source of truth for "what version of each helper is
installed". TemplateLoader validates `module.json.shared_library_deps` against
this dict and refuses templates whose declared `min_version` exceeds what's
installed.

Each helper's own `__init__.py::__version__` MUST match its entry here. A
consistency test (`tests/strategies/_shared/test_versions_consistent.py`)
verifies this on every test run.

Status legend:
  ✅ built     — helper exists, has tests, version entry is real
  🚧 planned   — entry reserved but helper not yet built (Phase 7 sub-phase TBD)

When you build a planned helper:
  1. Bump its entry from 🚧 to actual semver (e.g. "1.0.0")
  2. Create the helper subdir + __init__.py + core.py
  3. Add tests at desk/code/tests/strategies/_shared/<name>/
  4. Update SHARED_LIBRARY_GUIDE.md §6 catalog status
"""

from __future__ import annotations

# Sub-phase 7a — built (5 foundational utilities + risk_calculator + atr_helper)
# Other entries are 🚧 reserved for later sub-phases (7b: V17-critical, 7f: rest)

SHARED_LIBRARY_VERSIONS: dict[str, str] = {
    # ---------- 7a: foundational utilities (✅ built) ----------
    "bar_utils": "1.0.0",
    "timeframe_utils": "1.0.0",
    "candle_pattern_utils": "1.0.0",
    "risk_calculator": "1.0.0",
    "atr_helper": "1.0.0",

    # ---------- 7b: V17-critical (✅ built) ----------
    "swing_tracker": "1.1.0",  # sub-7L: strict_side="either" mode for V17
    "bos_detector": "1.1.0",  # sub-7L: anti-pattern filters (V17)
    "fvg_detector": "1.0.0",
    "liquidity_sweep_detector": "1.1.0",  # sub-7L: 2-bar close-back window
    "htf_bias_calculator": "1.2.0",  # sub-7k.2: EMA-smoothed slope mode for V17
    "partial_exit_helper": "1.0.0",

    # ---------- 7f: remaining helpers (✅ built) ----------
    "time_in_trade_tracker": "1.0.0",
    "correlation_check": "1.0.0",
    "order_block_detector": "1.0.0",
    "killzone_filter": "1.0.0",
    "session_filter": "1.0.0",
    "adx_filter": "1.0.0",
    "anchored_vwap": "1.0.0",
    "rsi_divergence_detector": "1.0.0",
    "volume_profile": "1.0.0",
    "trailing_stop": "1.0.0",
    "pyramid_mechanics": "1.0.0",
}
