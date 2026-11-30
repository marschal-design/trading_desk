"""ReconcileConsumer tests (Phase 9.E step 7) — broker-vs-strategy orphan handling."""

from __future__ import annotations

from modules.broker_bridge import ReconcileConsumer


class _Harness:
    """Wires injectable callbacks + records actions for assertions."""

    def __init__(self, *, owned: dict[int, str], has_pos: set[int], account_type: str):
        self.owned = owned  # magic -> instance_id
        self.has_pos = has_pos  # magics whose instance expects an open position
        self.account_type = account_type
        self.closed: list[tuple[str, int, str]] = []
        self.alerts: list[tuple[str, str, str]] = []

    def consumer(self) -> ReconcileConsumer:
        return ReconcileConsumer(
            owner_lookup=lambda m: self.owned.get(m),
            has_open_position=lambda m: m in self.has_pos,
            account_type_lookup=lambda _aid: self.account_type,
            close_position=lambda aid, t, r: self.closed.append((aid, t, r)),
            alert=lambda aid, msg, sev: self.alerts.append((aid, msg, sev)),
        )


def _pos(ticket: int, magic: int, instrument: str = "BTCUSD") -> dict:
    return {
        "ticket": ticket,
        "magic": magic,
        "instrument": instrument,
        "side": "buy",
        "lots": 0.1,
        "entry_price": 65000.0,
    }


class TestMatch:
    def test_known_instance_with_open_position_is_match(self) -> None:
        h = _Harness(
            owned={18001001: "v2.18001.ic_demo_5.v10"}, has_pos={18001001}, account_type="demo"
        )
        findings = h.consumer().reconcile("ic_demo_5", [_pos(5000001, 18001001)])
        assert len(findings) == 1
        assert findings[0].kind == "match"
        assert findings[0].action == "none"
        assert h.closed == []
        assert h.alerts == []


class TestLiveOrphan:
    def test_unknown_magic_on_live_is_closed_and_alarmed(self) -> None:
        h = _Harness(owned={}, has_pos=set(), account_type="live")
        findings = h.consumer().reconcile("ic_live_1", [_pos(5000009, 999999)])
        assert findings[0].kind == "orphan"
        assert findings[0].action == "closed"
        assert h.closed == [("ic_live_1", 5000009, "reconcile_orphan_close")]
        assert h.alerts[0][2] == "critical"

    def test_known_magic_but_no_open_position_on_live_is_closed(self) -> None:
        # instance exists but strategy-state shows no open position → diverged → orphan
        h = _Harness(owned={18001001: "v2.18001.ic_live_1.v10"}, has_pos=set(), account_type="live")
        findings = h.consumer().reconcile("ic_live_1", [_pos(5000010, 18001001)])
        assert findings[0].action == "closed"
        assert findings[0].instance_id == "v2.18001.ic_live_1.v10"
        assert h.closed and h.closed[0][1] == 5000010


class TestDemoOrphan:
    def test_demo_orphan_is_alarmed_not_closed(self) -> None:
        h = _Harness(owned={18001001: "v2.18001.ic_demo_5.v10"}, has_pos=set(), account_type="demo")
        findings = h.consumer().reconcile("ic_demo_5", [_pos(5000011, 18001001)])
        assert findings[0].action == "alarm_only"
        assert h.closed == []  # demo: never auto-close
        assert h.alerts[0][2] == "warn"
        # provenance preserved: the instance_id is in the finding + alert
        assert findings[0].instance_id == "v2.18001.ic_demo_5.v10"
        assert "v2.18001.ic_demo_5.v10" in h.alerts[0][1]

    def test_demo_unknown_magic_alarmed_with_unknown_marker(self) -> None:
        h = _Harness(owned={}, has_pos=set(), account_type="demo")
        findings = h.consumer().reconcile("ic_demo_5", [_pos(5000012, 424242)])
        assert findings[0].action == "alarm_only"
        assert findings[0].instance_id is None
        assert "UNKNOWN" in h.alerts[0][1]


class TestMixed:
    def test_snapshot_with_match_and_orphan(self) -> None:
        h = _Harness(owned={18001001: "i_a"}, has_pos={18001001}, account_type="live")
        findings = h.consumer().reconcile("ic_live_1", [_pos(1, 18001001), _pos(2, 777)])
        kinds = {f.ticket: f.kind for f in findings}
        assert kinds == {1: "match", 2: "orphan"}
        # only the orphan got closed
        assert h.closed == [("ic_live_1", 2, "reconcile_orphan_close")]
