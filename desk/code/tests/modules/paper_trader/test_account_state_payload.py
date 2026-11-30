"""The paper `account.state` payload must be rehydratable by its consumers.

The compliance gate and the snapshot persister both rebuild an `AccountSnapshot`
from the bus payload via `snapshot_from_payload`, which requires the full
`PositionSnapshot` field set. A publisher that omits one of those keys does not
degrade gracefully: the gate logs "malformed payload", drops the snapshot, and then
rejects every order with `account_state_missing`. That regression shipped once; this
test is what makes it impossible to ship again.
"""

from __future__ import annotations

from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path

from modules.account_state.models import PositionSnapshot, snapshot_from_payload
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from modules.paper_trader.winglet import _InstanceState, _OpenPosition

REPO_ROOT = Path(__file__).resolve().parents[5]
DEFAULT_COSTS_PATH = REPO_ROOT / "desk" / "paper" / "default_costs.json"


def _winglet_with_one_position() -> PaperTraderWinglet:
    costs = load_default_costs(DEFAULT_COSTS_PATH)
    winglet = PaperTraderWinglet(
        platform_engine=None,
        journals_engine=None,
        cost_model=costs,  # type: ignore[arg-type]
    )
    inst = _InstanceState(
        instance_id="i1", account_id="paper_1", magic=1, balance=100_000.0, equity=100_000.0
    )
    inst.open_positions[1000] = _OpenPosition(
        ticket=1000,
        trade_id="trade-1",
        instance_id="i1",
        instrument="AUDUSD",
        direction="long",
        lots=0.1,
        entry_price=0.65000,
        stop_price=0.64900,
        target_price=0.65200,
        risk_at_entry_usd=100.0,
        target_at_entry_usd=200.0,
        rr_at_entry=2.0,
        commission_entry_usd=0.0,
        current_price=0.65050,
        opened_at=datetime(2026, 11, 23, tzinfo=UTC),
    )
    winglet._instances["i1"] = inst
    return winglet


def test_position_payload_carries_every_position_snapshot_field() -> None:
    rows = _winglet_with_one_position()._open_position_payloads("paper_1")

    required = {f.name for f in fields(PositionSnapshot) if f.name != "is_orphan"}
    missing = required - set(rows[0])
    assert not missing, f"payload is missing {sorted(missing)}"
    # Cockpit needs the instance id to address close/modify commands.
    assert rows[0]["instance_id"] == "i1"


def test_account_state_payload_round_trips_through_the_gate_parser() -> None:
    rows = _winglet_with_one_position()._open_position_payloads("paper_1")
    payload = {
        "account_id": "paper_1",
        "ts_utc": datetime(2026, 11, 23, 12, tzinfo=UTC).isoformat(),
        "balance": 100_000.0,
        "equity": 100_050.0,
        "floating_pnl_usd": 50.0,
        "open_positions": rows,
        "day_start_balance": 100_000.0,
        "day_start_equity": 100_000.0,
        "peak_equity_today": 100_050.0,
        "peak_equity_all_time": 100_050.0,
        "initial_balance": 100_000.0,
        "dd_today_pct": 0.0,
        "dd_total_pct": 0.0,
        "trigger": "poll",
    }

    snap = snapshot_from_payload(payload)

    assert snap.open_positions_count == 1
    position = snap.open_positions[0]
    assert position.ticket == 1000
    assert position.risk_at_entry_usd == 100.0
    assert position.rr_at_entry == 2.0
    assert position.opened_at.tzinfo is not None
