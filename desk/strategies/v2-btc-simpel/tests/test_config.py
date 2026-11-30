"""Config load + bucket-A/B override semantics."""

from __future__ import annotations

from pathlib import Path

from v2_strategy import V2BtcSimpel


def _strat(tmp_path):
    s = V2BtcSimpel(instance_path=tmp_path)
    s.init()
    return s


class TestConfig:
    def test_default_is_v10(self, tmp_path: Path) -> None:
        s = _strat(tmp_path)
        assert s._b["entry_fib"] == 0.71
        assert s._b["ob_mode"] == "with_ob"
        assert s._b["fib0_confirm_candles"] == 4
        assert s._b["htf"] is False
        assert s._b["long_only"] is False

    def test_bucket_a_structural(self, tmp_path: Path) -> None:
        s = _strat(tmp_path)
        assert s._a["swing_length"] == 7
        assert s._a["rr_target"] == 2.0
        assert s._a["max_bars_in_trade"] == 96

    def test_update_config_rejects_bucket_a(self, tmp_path: Path) -> None:
        s = _strat(tmp_path)
        assert s.update_config({"swing_length": 9}) is False
        assert s._a["swing_length"] == 7

    def test_update_config_accepts_bucket_b(self, tmp_path: Path) -> None:
        s = _strat(tmp_path)
        assert s.update_config({"entry_fib": 0.60}) is True
        assert s._b["entry_fib"] == 0.60

    def test_instance_config_override_v11(self, tmp_path: Path) -> None:
        """An instance config.json overrides default_config (Model B)."""
        import json
        cfg = json.loads((Path(__file__).parents[1] / "default_config.json").read_text())
        cfg["bucket_b_overrideable"]["entry_fib"] = 0.60  # V11
        (tmp_path / "config.json").write_text(json.dumps(cfg))
        s = V2BtcSimpel(instance_path=tmp_path)
        s.init()
        assert s._b["entry_fib"] == 0.60

    def test_htf_engine_only_when_enabled(self, tmp_path: Path) -> None:
        import json
        s = _strat(tmp_path)
        assert s._htf_engine is None  # V10: htf=false
        cfg = json.loads((Path(__file__).parents[1] / "default_config.json").read_text())
        cfg["bucket_b_overrideable"]["htf"] = True  # VHTF
        (tmp_path / "config.json").write_text(json.dumps(cfg))
        s2 = V2BtcSimpel(instance_path=tmp_path)
        s2.init()
        assert s2._htf_engine is not None
