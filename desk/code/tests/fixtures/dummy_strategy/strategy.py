"""Dummy strategy — test fixture for Phase 4 harness validation.

Logic (interface v2 — Phase 6d.3+):
  - Every N candles, fire a LONG signal with fixed SL/TP in pips.
  - place_order returns a PendingFill marker; we store its ticket_id.
  - The actual fill (FillEvent) arrives via on_position_update — we then
    promote the pending state to an open position.
  - After M candles in position, close manually via close_position.
  - Close confirmation arrives via on_position_update(CloseEvent), which
    we treat as the cue to clear our open-position state.

Used by orchestrator + paper-trader tests. Not a real strategy.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from modules.candle_importer.models import Bar
from modules.strategy_harness import (
    AccountHandle,
    Direction,
    OrderRequest,
    StrategyBase,
)
from modules.strategy_harness.account_handle import (
    CloseEvent,
    FillEvent,
    PositionUpdateEvent,
    RejectedSignal,
)


class DummyStrategy(StrategyBase):
    name = "dummy"
    magic_base = 9999
    template_version = "0.2.0"

    def init(self) -> bool:
        cfg_path = self.instance_path / "config.json"
        if cfg_path.exists():
            self.config = json.loads(cfg_path.read_text(encoding="utf-8"))
        else:
            # Fall back to default_config (in test fixture root)
            default_path = Path(__file__).parent / "default_config.json"
            self.config = json.loads(default_path.read_text(encoding="utf-8"))
        self.state = {
            "candles_seen": 0,
            "candles_since_entry": 0,
            "pending": False,  # set BEFORE place_order, cleared on Fill/Reject
            "pending_ticket": None,  # ticket_id from PendingFill (post-call)
            "open_ticket": None,  # confirmed ticket after FillEvent
            "last_action": "init",
        }
        return True

    def start(self, account_handle: AccountHandle) -> bool:
        self.account = account_handle
        self.state["last_action"] = "started"
        return True

    def stop(self) -> bool:
        self.state["last_action"] = "stopped"
        return True

    def kill(self) -> bool:
        if self.account is not None and self.state.get("open_ticket"):
            self.account.close_position(self.state["open_ticket"], reason="crisis_kill")
        self.state["open_ticket"] = None
        self.state["pending"] = False
        self.state["pending_ticket"] = None
        self.state["last_action"] = "killed"
        return True

    def heartbeat(self) -> dict[str, Any]:
        return {
            "status": "running",
            "last_action": self.state["last_action"],
            "open_positions_count": 1 if self.state.get("open_ticket") else 0,
            "pending_count": 1 if self.state.get("pending_ticket") else 0,
            "candles_seen": self.state["candles_seen"],
        }

    def get_state(self) -> dict[str, Any]:
        return dict(self.state)

    def update_config(self, diff: dict[str, Any]) -> bool:
        bucket_a = set(self.config.get("bucket_a_locked", {}).keys()) - {"_comment"}
        for key in diff:
            if key in bucket_a:
                return False
        bucket_b = self.config.setdefault("bucket_b_overrideable", {})
        bucket_b.update(diff)
        return True

    # ---------- Event handlers ----------

    def on_candle(self, candle: Bar) -> None:
        if self.account is None:
            return
        self.state["candles_seen"] += 1
        bucket_a = self.config["bucket_a_locked"]

        # In a confirmed position → check time-based exit
        if self.state.get("open_ticket"):
            self.state["candles_since_entry"] += 1
            if self.state["candles_since_entry"] >= bucket_a["exit_after_n_candles"]:
                self.account.close_position(self.state["open_ticket"], reason="timeout")
                self.state["last_action"] = "close_requested_timeout"
                # We do NOT clear open_ticket here — wait for CloseEvent confirmation
                # via on_position_update, then clear in that handler.
            return

        # In pending state — already submitted but not yet filled. Skip new signals
        # to avoid double-orders.
        if self.state.get("pending"):
            return

        # Not in position → maybe signal
        if self.state["candles_seen"] % bucket_a["signal_every_n_candles"] != 0:
            return

        pip = 0.0001  # AUDUSD pip size
        stop = candle.close - bucket_a["stop_pips"] * pip
        target = candle.close + bucket_a["target_pips"] * pip
        order = OrderRequest(
            instrument=candle.symbol,
            direction=Direction.LONG,
            lots=0.01,
            stop_price=stop,
            target_price=target,
        )
        # Reserve the pending slot BEFORE place_order so that any
        # synchronous FillEvent delivery (test mocks) still finds a
        # legitimate pending state in on_position_update.
        self.state["pending"] = True
        pending = self.account.place_order(order)
        self.state["pending_ticket"] = pending.ticket_id
        self.state["last_action"] = f"submitted_ticket_{pending.ticket_id}"

    def on_position_update(self, event: PositionUpdateEvent) -> None:
        if isinstance(event, FillEvent):
            # Order filled — promote pending to open. We accept the FillEvent
            # if either (a) pending_ticket matches (normal async flow) or
            # (b) pending=True and pending_ticket not yet set (mock-driven
            # sync test flow where the FillEvent fires inside place_order).
            if self.state.get("pending_ticket") == event.ticket_id or self.state.get("pending"):
                self.state["open_ticket"] = event.ticket_id
                self.state["pending"] = False
                self.state["pending_ticket"] = None
                self.state["candles_since_entry"] = 0
                self.state["last_action"] = f"filled_ticket_{event.ticket_id}"
        elif isinstance(event, CloseEvent):
            # Position closed (TP/SL/timeout/crisis) — clear open state
            if self.state.get("open_ticket") == event.ticket_id:
                self.state["open_ticket"] = None
                self.state["candles_since_entry"] = 0
                self.state["last_action"] = f"closed_{event.exit_reason}"
        elif isinstance(event, RejectedSignal) and (
            self.state.get("pending_ticket") == event.ticket_id or self.state.get("pending")
        ):
            # Order rejected before fill — clear pending state
            self.state["pending"] = False
            self.state["pending_ticket"] = None
            self.state["last_action"] = f"rejected_{event.reason}"
