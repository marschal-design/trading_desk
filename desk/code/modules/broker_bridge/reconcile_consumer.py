"""ReconcileConsumer — brain-side broker-vs-strategy reconciliation (Phase 9.E step 7).

The subprocess (BrokerBridgeWinglet) is the only thing that can see MT5, so on boot it
publishes `broker.positions.<account_id>` (its positions_get truth). This consumer runs
in the BRAIN and DECIDES, because it owns strategy-state + crisis/kill coordination.

For each broker position it asks: does a live strategy instance own this magic?
  - Known + the instance expects an open position  → MATCH (no action).
  - Known magic but the strategy has NO open position, OR unknown magic → ORPHAN.

Orphan policy (Stijn 2026-06-01):
  - LIVE  → always safe-close + alarm (never leave an unattributed real-money position).
  - DEMO  → alarm + log the instance_id (keep strategy provenance; data still valuable;
            copies get closed by correlation / claude-admin). Stijn never manually trades
            platform-managed accounts, so orphans = rare error exceptions.

Injectable callbacks keep it CI-testable without a real orchestrator/bus:
  - owner_lookup(magic)      -> instance_id | None   (is this magic a known instance?)
  - has_open_position(magic) -> bool                 (does that instance expect an open pos?)
  - account_type_lookup(account_id) -> "demo"|"live" (orphan policy branch)
  - close_position(account_id, ticket, reason)       (kill action — live, + demo copies later)
  - alert(account_id, message, severity)             (operator alert)
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReconcileFinding:
    account_id: str
    ticket: int
    magic: int
    instrument: str
    kind: str  # "match" | "orphan"
    action: str  # "none" | "closed" | "alarm_only"
    instance_id: str | None
    detail: str = ""


class ReconcileConsumer:
    """Compares a broker positions snapshot against strategy-state + acts on orphans."""

    def __init__(
        self,
        *,
        owner_lookup: Callable[[int], str | None],
        has_open_position: Callable[[int], bool],
        account_type_lookup: Callable[[str], str],
        close_position: Callable[[str, int, str], None],
        alert: Callable[[str, str, str], None],
    ) -> None:
        self._owner_lookup = owner_lookup
        self._has_open_position = has_open_position
        self._account_type_lookup = account_type_lookup
        self._close_position = close_position
        self._alert = alert

    def reconcile(self, account_id: str, positions: list[dict]) -> list[ReconcileFinding]:
        """Process one `broker.positions.<account_id>` snapshot. Returns findings
        (one per broker position) + performs the orphan actions.
        """
        account_type = self._account_type_lookup(account_id)
        findings: list[ReconcileFinding] = []
        for p in positions:
            findings.append(self._reconcile_one(account_id, account_type, p))
        return findings

    def _reconcile_one(self, account_id: str, account_type: str, p: dict) -> ReconcileFinding:
        ticket = int(p.get("ticket", 0))
        magic = int(p.get("magic", 0))
        instrument = str(p.get("instrument", ""))
        owner = self._owner_lookup(magic)

        # MATCH: a known instance owns this magic AND expects an open position.
        if owner is not None and self._has_open_position(magic):
            return ReconcileFinding(
                account_id=account_id,
                ticket=ticket,
                magic=magic,
                instrument=instrument,
                kind="match",
                action="none",
                instance_id=owner,
            )

        # ORPHAN: unknown magic, or known instance that has NO open position
        # (strategy-state diverged from broker reality).
        detail = (
            "unknown magic — no instance owns it"
            if owner is None
            else f"instance {owner} has no open position but broker does"
        )
        if account_type == "live":
            # Always safe-close + alarm on live.
            try:
                self._close_position(account_id, ticket, "reconcile_orphan_close")
            except Exception as e:  # noqa: BLE001 — alert even if close fails
                _log.warning("orphan close failed for %s ticket %d: %s", account_id, ticket, e)
            self._alert(
                account_id,
                f"LIVE orphan position closed: ticket={ticket} magic={magic} "
                f"instrument={instrument} ({detail})",
                "critical",
            )
            return ReconcileFinding(
                account_id=account_id,
                ticket=ticket,
                magic=magic,
                instrument=instrument,
                kind="orphan",
                action="closed",
                instance_id=owner,
                detail=detail,
            )
        # DEMO (and anything non-live): alarm + log, keep the position.
        self._alert(
            account_id,
            f"DEMO orphan position (left open): ticket={ticket} magic={magic} "
            f"instrument={instrument} instance={owner or 'UNKNOWN'} ({detail})",
            "warn",
        )
        return ReconcileFinding(
            account_id=account_id,
            ticket=ticket,
            magic=magic,
            instrument=instrument,
            kind="orphan",
            action="alarm_only",
            instance_id=owner,
            detail=detail,
        )
