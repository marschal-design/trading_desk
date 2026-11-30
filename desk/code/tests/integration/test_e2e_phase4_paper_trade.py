"""Phase 4 done criterium — superseded in Phase 6d.6.

The original Phase 4 e2e wired StrategyOrchestrator + GatedAccountHandle +
PaperAccountHandle in-process. That architecture is gone — paper-trader
is its own winglet (6d.4), the in-process fill engine is removed (6d.5),
and the compliance gate is now a callable injected into BusAccountHandle
(6d.5), not a decorator.

Coverage of the original 5 tests is now distributed:

  - "paper trade writes journal"          → tests/modules/paper_trader/
                                            test_winglet.py::test_signal_fills_at_next_bar_open
                                            (asserts Trade row + journal write)
  - "gate blocks news-restricted signal"  → tests/modules/strategy_harness/
                                            test_bus_account_handle.py::test_gate_denied_*
                                            (gate rejects, RejectedSignal dispatched)
  - "AccountStateProvider snapshots"      → tests/modules/account_state/test_provider.py
  - "crisis lock blocks open signal"      → tests/modules/strategy_harness/
                                            test_winglet.py::test_winglet_propagates_crisis_*
                                            + tests/modules/paper_trader/
                                            test_winglet.py::test_crisis_kill_all_*
  - "DD breach blocks new signal"         → tests/modules/strategy_harness/
                                            test_bus_account_handle.py::test_gate_denied_*

The full-platform integration (multi-winglet on one bus) lives in
test_e2e_phase6c_done.py.

This file is kept as a marker — running pytest on it asserts that the
new coverage is in place. Delete the file in Phase 7 sub-7a if the new
coverage holds up through pilot validation.
"""

from __future__ import annotations

from pathlib import Path


def test_phase4_e2e_superseded_by_6d6_marker_exists() -> None:
    """Smoke check that the substitute test files exist where the docstring
    claims they do. If any of these paths disappear we'd lose Phase 4
    behavioral coverage and need to write a replacement before deleting
    this marker.
    """
    here = Path(__file__).resolve().parent
    code = here.parent.parent
    substitutes = [
        code / "tests" / "modules" / "paper_trader" / "test_winglet.py",
        code / "tests" / "modules" / "strategy_harness" / "test_bus_account_handle.py",
        code / "tests" / "modules" / "strategy_harness" / "test_winglet.py",
        code / "tests" / "modules" / "account_state" / "test_provider.py",
        code / "tests" / "integration" / "test_e2e_phase6c_done.py",
    ]
    missing = [p for p in substitutes if not p.is_file()]
    assert not missing, f"Phase 4 coverage substitutes missing: {missing}"
