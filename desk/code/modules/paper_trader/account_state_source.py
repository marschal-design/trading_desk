"""Paper account-state source (Phase 9.C).

The compliance gate (PropDemoManager) reads account state from a bus-fed cache
populated by `account.state.<account_id>` events. Real broker accounts get those
from `AccountStateProvider` polling MT5. Paper accounts have no MT5 to poll — so
without a source, the SEC1 gate sees `account_state_missing` and rejects every
paper trade.

This module is the PAPER source: it aggregates the paper-trader's per-instance
bookkeeping (`_InstanceState.balance/equity`) up to the ACCOUNT level (an account
may host N instances — equity is summed), tracks a per-account `ReferenceState`
for drawdown, and builds the SAME snapshot dict shape that the gate cache reads.

It is broker-agnostic in spirit: it is one concrete implementation of "something
that fills account.state.<id>". The demo/live source (Phase 9.E, MT5 account_info
via the live handle) is the sibling implementation behind the same contract.

Design notes:
  - equity aggregation = sum over instances on the account (balance + floating).
    Documented semantics: a paper "account" is the sum of its instances' notional
    books. For the 9.H test (distinct accounts, ~1 instance each) this is trivial;
    the sum keeps it correct as N grows.
  - reference state (day_start, peaks) is in-memory per account. Paper is
    statistics-first (6e.1) so we do NOT persist it to analytics.db here; a paper
    restart re-seeds the reference from the first post-restart aggregate. DD is a
    safety net for paper, not an audited metric. (Demo/live persistence = 9.E.)
  - bar time drives `ts_utc` so the gate's staleness check passes during replay
    (wall-clock would look stale against 2024 bars).
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from modules.account_state.computed import (
    ReferenceState,
    apply_snapshot_to_reference,
    compute_dd_pct,
)

if TYPE_CHECKING:
    from .winglet import _InstanceState


class PaperAccountStateSource:
    """Aggregates per-instance paper books into per-account snapshots.

    Stateless w.r.t. instances (reads them on demand); holds only the per-account
    `ReferenceState` between calls.
    """

    def __init__(self) -> None:
        self._refs: dict[str, ReferenceState] = {}

    def account_ids_for(self, instances: dict[str, _InstanceState]) -> set[str]:
        return {inst.account_id for inst in instances.values()}

    def build_snapshot(
        self,
        account_id: str,
        instances: dict[str, _InstanceState],
        ts_utc: datetime,
        *,
        trigger: str = "poll",
        open_positions: list[dict] | None = None,
    ) -> dict | None:
        """Aggregate all instances on `account_id` into a gate-shaped snapshot dict.

        Returns None if the account has no instances (nothing to report). The dict
        matches `_snapshot_to_payload` / what `PropDemoManagerWinglet._handle_account_state`
        consumes (the fields the gate's `is_action_allowed` actually reads:
        balance, equity, ts_utc, dd_today_pct, dd_total_pct + the reference points).

        `open_positions` is caller-supplied detail for the cockpit (the gate does
        not read it): the winglet has the cost model needed for unrealized PnL.
        """
        on_account = [i for i in instances.values() if i.account_id == account_id]
        if not on_account:
            return None

        balance = sum(i.balance for i in on_account)
        equity = sum(i.equity for i in on_account)
        floating = equity - balance

        ref = self._advance_reference(account_id, balance, equity, ts_utc)
        dd_today = compute_dd_pct(ref.peak_equity_today, equity)
        dd_total = compute_dd_pct(ref.peak_equity_all_time, equity)

        return {
            "account_id": account_id,
            "ts_utc": ts_utc.isoformat(),
            "balance": balance,
            "equity": equity,
            "margin": 0.0,
            "free_margin": equity,
            "margin_level_pct": 0.0,
            "floating_pnl_usd": floating,
            "open_positions": list(open_positions or []),
            "day_start_balance": ref.day_start_balance,
            "day_start_equity": ref.day_start_equity,
            "peak_equity_today": ref.peak_equity_today,
            "peak_equity_all_time": ref.peak_equity_all_time,
            "initial_balance": ref.initial_balance,
            "dd_today_pct": dd_today,
            "dd_total_pct": dd_total,
            "trigger": trigger,
        }

    def _advance_reference(
        self, account_id: str, balance: float, equity: float, ts_utc: datetime
    ) -> ReferenceState:
        ref = self._refs.get(account_id)
        if ref is None:
            # Seed on first sight: today's start = this aggregate; peaks = equity.
            from datetime import UTC

            day = ts_utc.astimezone(UTC).date() if ts_utc.tzinfo else ts_utc.date()
            ref = ReferenceState(
                account_id=account_id,
                current_utc_date=day,
                day_start_balance=balance,
                day_start_equity=equity,
                peak_equity_today=equity,
                peak_equity_all_time=equity,
                initial_balance=balance,  # static total-DD anchor (#10)
            )
            self._refs[account_id] = ref
            return ref
        new_ref, _rolled = apply_snapshot_to_reference(ref, balance, equity, ts_utc)
        self._refs[account_id] = new_ref
        return new_ref
