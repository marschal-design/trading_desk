"""Execution-arming gate (Phase 9.E step 2).

Stijn's safety requirement: a live/demo account must NEVER fire a trade that
wasn't intended or approved. The SEC1 compliance gate (upstream, in
BusAccountHandle) checks DD/news/weekend for all account types — but it does NOT
answer "is this instance even allowed to place REAL orders on this account?".

The arming gate is that missing chokepoint. The BrokerBridgeWinglet refuses EVERY
order unless the instance is ARMED:
  - an arming record exists for the instance_id, AND
  - it is armed for the bridge's account_id (no cross-account leakage), AND
  - the order's magic matches the instance's registered magic (no spoofed tag).

A signal that arrives un-armed, for the wrong account, or with a mismatched magic
is hard-blocked before order_send — the platform fails CLOSED for real money.

Arming is explicit + revocable (disarm on stop/kill/crisis). This is also the
natural seam to later require a fresh approval/whitelist (e.g. dual-confirm
LIVE_ACCOUNT_ACTIVATED) before a live magic may trade.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ArmingDenyReason(StrEnum):
    NOT_ARMED = "not_armed"  # no arming record for this instance
    WRONG_ACCOUNT = "wrong_account"  # armed for a different account
    MAGIC_MISMATCH = "magic_mismatch"  # order magic != registered magic
    DISARMED = "disarmed"  # arming record exists but is disarmed


@dataclass(frozen=True)
class ArmingDecision:
    allowed: bool
    reason: str  # "armed" when allowed, else an ArmingDenyReason value
    detail: str = ""


@dataclass
class _ArmRecord:
    instance_id: str
    account_id: str
    account_type: str  # demo | live (paper never reaches the bridge)
    magic: int
    armed: bool = True


class ExecutionArmingGate:
    """Per-account arming registry + check. One gate per BrokerBridgeWinglet
    (i.e. per account × terminal).
    """

    def __init__(self, *, account_id: str) -> None:
        self.account_id = account_id
        self._records: dict[str, _ArmRecord] = {}

    # ---------- Registry mutations ----------

    def arm(self, *, instance_id: str, account_id: str, account_type: str, magic: int) -> None:
        """Register + arm an instance for execution on this bridge's account.

        Silently ignores instances belonging to a different account (the
        supervisor wires one bridge per account; a stray arm for another account
        is a no-op rather than a cross-account hole).
        """
        if account_id != self.account_id:
            return
        self._records[instance_id] = _ArmRecord(
            instance_id=instance_id,
            account_id=account_id,
            account_type=account_type,
            magic=magic,
            armed=True,
        )

    def disarm(self, instance_id: str) -> None:
        """Disarm an instance (stop/kill/crisis). Keeps the record so a later
        arm() re-enables; the order path stays blocked while disarmed.
        """
        rec = self._records.get(instance_id)
        if rec is not None:
            rec.armed = False

    def rearm_all(self) -> list[str]:
        """Re-arm every registered instance (crisis cleared). Returns the ids.

        `crisis.clear` removes the lockfile; without this the bridges stayed
        disarmed forever and every order was rejected with `arming_disarmed`.
        """
        for rec in self._records.values():
            rec.armed = True
        return sorted(self._records)

    def disarm_all(self) -> list[str]:
        """Disarm every registered instance (crisis kill). Returns the ids.

        Disarming only instances with an *open position* left armed instances free
        to open a new one immediately after the kill.
        """
        for rec in self._records.values():
            rec.armed = False
        return sorted(self._records)

    def remove(self, instance_id: str) -> None:
        """Fully forget an instance (despawn)."""
        self._records.pop(instance_id, None)

    def is_armed(self, instance_id: str) -> bool:
        rec = self._records.get(instance_id)
        return rec is not None and rec.armed

    def magic_for(self, instance_id: str) -> int | None:
        rec = self._records.get(instance_id)
        return rec.magic if rec is not None else None

    def account_type_for(self, instance_id: str) -> str | None:
        rec = self._records.get(instance_id)
        return rec.account_type if rec is not None else None

    # ---------- The gate ----------

    def check(self, *, instance_id: str, magic: int) -> ArmingDecision:
        """Decide whether an order from `instance_id` tagged `magic` may be sent.

        Fails CLOSED: any uncertainty → deny.
        """
        rec = self._records.get(instance_id)
        if rec is None:
            return ArmingDecision(
                allowed=False,
                reason=ArmingDenyReason.NOT_ARMED.value,
                detail=f"no arming record for {instance_id}",
            )
        if rec.account_id != self.account_id:
            return ArmingDecision(
                allowed=False,
                reason=ArmingDenyReason.WRONG_ACCOUNT.value,
                detail=f"armed for {rec.account_id}, bridge is {self.account_id}",
            )
        if not rec.armed:
            return ArmingDecision(
                allowed=False,
                reason=ArmingDenyReason.DISARMED.value,
                detail=f"{instance_id} is disarmed",
            )
        if rec.magic != magic:
            return ArmingDecision(
                allowed=False,
                reason=ArmingDenyReason.MAGIC_MISMATCH.value,
                detail=f"order magic {magic} != registered {rec.magic}",
            )
        return ArmingDecision(allowed=True, reason="armed")
