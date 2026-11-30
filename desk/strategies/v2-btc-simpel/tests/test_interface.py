"""StrategyBase v2 ABC conformance for V2 BTC Simpel."""

from __future__ import annotations

import json
from pathlib import Path

from v2_strategy import V2BtcSimpel


class TestStrategyBaseConformance:
    def test_inherits_from_strategy_base(self) -> None:
        from modules.strategy_harness import StrategyBase
        assert issubclass(V2BtcSimpel, StrategyBase)

    def test_class_attributes(self) -> None:
        assert V2BtcSimpel.name == "v2-btc-simpel"
        assert V2BtcSimpel.magic_base == 18001  # renamed magic→magic_base in Phase 9.B
        assert V2BtcSimpel.template_version == "1.0.0"

    def test_required_methods(self) -> None:
        required = {"init", "start", "stop", "kill", "heartbeat", "get_state",
                    "update_config", "on_position_update", "on_candle"}
        for m in required:
            assert callable(getattr(V2BtcSimpel, m)), f"missing {m}"

    def test_init_returns_true(self, tmp_path: Path) -> None:
        assert V2BtcSimpel(instance_path=tmp_path).init() is True

    def test_start_binds_account(self, tmp_path: Path) -> None:
        from _helpers import MockAccountHandle
        s = V2BtcSimpel(instance_path=tmp_path)
        s.init()
        h = MockAccountHandle()
        assert s.start(h) is True
        assert s.account is h

    def test_heartbeat_keys(self, tmp_path: Path) -> None:
        s = V2BtcSimpel(instance_path=tmp_path)
        s.init()
        hb = s.heartbeat()
        for k in ("status", "last_action", "phase", "open_positions_count"):
            assert k in hb
        assert hb["status"] == "running"

    def test_state_json_serializable(self, tmp_path: Path) -> None:
        s = V2BtcSimpel(instance_path=tmp_path)
        s.init()
        restored = json.loads(json.dumps(s.get_state()))
        assert restored["phase"] == "idle"

    def test_kill_idle(self, tmp_path: Path) -> None:
        from _helpers import MockAccountHandle
        s = V2BtcSimpel(instance_path=tmp_path)
        s.init()
        s.start(MockAccountHandle())
        assert s.kill() is True
        assert s.state["phase"] == "idle"
