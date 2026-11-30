"""State serialization round-trip (recovery format)."""

from __future__ import annotations

import json
from pathlib import Path

from v2_strategy import V2BtcSimpel


def test_state_round_trip(tmp_path: Path) -> None:
    s = V2BtcSimpel(instance_path=tmp_path)
    s.init()
    # Mutate some state fields then ensure they survive JSON round-trip.
    s.state["phase"] = "in_position"
    s.state["open_ticket"] = 1234
    s.state["last_emitted_bos_idx"] = 42
    restored = json.loads(json.dumps(s.get_state()))
    assert restored["phase"] == "in_position"
    assert restored["open_ticket"] == 1234
    assert restored["last_emitted_bos_idx"] == 42


def test_diag_counters_present(tmp_path: Path) -> None:
    s = V2BtcSimpel(instance_path=tmp_path)
    s.init()
    st = s.get_state()
    for k in ("diag_signals_emitted", "diag_armed_created", "diag_bos_followthrough_fail",
              "diag_fib0_not_confirmed", "diag_regime_skip"):
        assert k in st
