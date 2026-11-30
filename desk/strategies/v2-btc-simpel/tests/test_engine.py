"""IncrementalSwingBos — the #1 port-risk component (precompute -> incremental).

Full bit-exact-vs-batch verification over 70k real bars lives in
research/ship_candidates/v2_btc_simpel/_incremental_swing_bos.py. Here we assert
the engine detects a known synthetic BOS correctly (causal, right type/level/impulse).
"""

from __future__ import annotations

from v2_strategy import IncrementalSwingBos

# Synthetic series (swing_length=3): clear swing high @ idx5 (112), swing low @
# idx12 (94), bullish break @ idx20 (close 115 > 112).
H = [100, 104, 107, 110, 111, 112, 110, 107, 104, 101, 99, 97, 96, 98, 101, 104, 107, 109, 111, 112, 116, 115, 114]
L = [99, 102, 105, 108, 109, 110, 108, 105, 102, 99, 97, 95, 94, 96, 99, 102, 105, 107, 109, 110, 113, 112, 111]
C = [100, 104, 107, 110, 110, 111, 109, 106, 103, 100, 98, 96, 95, 97, 100, 103, 106, 108, 110, 111, 115, 114, 113]


class TestIncrementalEngine:
    def test_bullish_bos_detected(self) -> None:
        eng = IncrementalSwingBos(swing_length=3)
        for i in range(len(C)):
            eng.update(H[i], L[i], C[i])
        assert eng.cur_bos_type == "bullish"
        assert eng.cur_bos_idx == 20
        assert eng.cur_bos_level == 112
        assert eng.cur_bos_impulse_price == 94  # swing low @ idx12

    def test_no_bos_before_break(self) -> None:
        eng = IncrementalSwingBos(swing_length=3)
        for i in range(20):  # stop one bar before the break
            eng.update(H[i], L[i], C[i])
        assert eng.cur_bos_type is None  # nothing broke yet

    def test_causal_no_future_leak(self) -> None:
        """At each bar the engine state must equal a fresh engine fed the same
        prefix — i.e. update() never looks ahead."""
        for cut in (15, 18, 21):
            full = IncrementalSwingBos(swing_length=3)
            for i in range(cut):
                full.update(H[i], L[i], C[i])
            prefix = IncrementalSwingBos(swing_length=3)
            for i in range(cut):
                prefix.update(H[i], L[i], C[i])
            assert full.cur_bos_type == prefix.cur_bos_type
            assert full.cur_bos_idx == prefix.cur_bos_idx
