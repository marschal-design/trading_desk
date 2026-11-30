"""Gate tickets â€” proof that a signal came from a handle that ran the platform gate.

A strategy publishes `strategy.signal.<strategy>.<instance>` on a local bus with no
authentication. Sizing and the compliance gate (DD / news / weekend / crisis) live
inside the strategy's `BusAccountHandle`, so without a proof the executor can only
trust the payload: any local process that knows the topic could publish
`{"lots": 500, ...}` and it would reach MT5 or the paper fill engine.

A ticket is an HMAC over the exact order the handle decided to place, minted with a
secret generated once per brain boot and shared only with the executors (in-process
for the paper trader, environment for each execution subprocess). The executor
verifies the ticket and refuses a signal that was not minted with that secret, has
expired, or does not match the payload it is about to execute.

What this proves â€” and what it does not:

  * proves the signal was produced by something holding this boot's secret, i.e. a
    handle inside this brain rather than a process that merely knows the topic name;
  * does **not** make the bus a trust boundary. A local process that can read the
    brain's environment can mint its own tickets. Full isolation between local
    processes is out of scope (see `SECURITY.md`).

The executor is therefore the last gate *for the bus*, not a sandbox.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import time
from dataclasses import dataclass
from typing import Any

PREFIX = "v1"
DEFAULT_TTL_S = 60.0
# Clock skew allowance when comparing `issued_at` to the verifier's clock.
_MAX_CLOCK_SKEW_S = 30.0


@dataclass(frozen=True)
class TicketCheck:
    """The verdict on one signal's ticket."""

    ok: bool
    reason: str = "ok"  # ok | gate_ticket_missing | malformed | invalid | expired | mismatch
    detail: str = ""


def _canonical(body: dict[str, Any]) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sign(secret: str, body: dict[str, Any]) -> str:
    mac = hmac.new(secret.encode("utf-8"), _canonical(body), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")


def mint_ticket(
    secret: str,
    *,
    account_id: str,
    instance_id: str,
    strategy_id: str,
    magic: int,
    instrument: str,
    direction: str,
    lots: float,
    stop_price: float | None,
    target_price: float | None,
    ticket_id: int,
    ttl_s: float = DEFAULT_TTL_S,
    now: float | None = None,
) -> str:
    """Sign one order decision. The string goes on the signal as `gate_ticket`."""
    issued_at = float(time.time() if now is None else now)
    body: dict[str, Any] = {
        "account_id": account_id,
        "instance_id": instance_id,
        "strategy_id": strategy_id,
        "magic": int(magic),
        "instrument": instrument,
        "direction": direction,
        "lots": float(lots),
        "stop_price": None if stop_price is None else float(stop_price),
        "target_price": None if target_price is None else float(target_price),
        "ticket_id": int(ticket_id),
        "issued_at": issued_at,
        "expires_at": issued_at + float(ttl_s),
    }
    encoded = base64.urlsafe_b64encode(_canonical(body)).decode("ascii").rstrip("=")
    return f"{PREFIX}.{encoded}.{_sign(secret, body)}"


def _close(a: float | None, b: float | None, *, tol: float) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return math.isclose(float(a), float(b), rel_tol=0.0, abs_tol=tol)


def verify_ticket(
    secret: str,
    token: str | None,
    payload: dict[str, Any],
    *,
    account_id: str,
    price_tol: float = 1e-6,
    lots_tol: float = 1e-8,
    now: float | None = None,
) -> TicketCheck:
    """Check that `payload` carries a valid ticket for `account_id`.

    Every field the executor acts on is compared, so a valid ticket cannot be reused
    with a different size, stop or side â€” that would be a different order.
    """
    if not token:
        return TicketCheck(False, "gate_ticket_missing", "signal carries no gate_ticket")
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != PREFIX:
        return TicketCheck(False, "gate_ticket_malformed", "gate_ticket is not a v1 ticket")
    _, encoded, signature = parts
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        body = json.loads(raw)
    except (ValueError, TypeError) as exc:
        return TicketCheck(False, "gate_ticket_malformed", f"gate_ticket body unreadable: {exc}")
    if not isinstance(body, dict):
        return TicketCheck(False, "gate_ticket_malformed", "gate_ticket body is not an object")

    # Signature first: nothing in the body may be trusted before this passes.
    if not hmac.compare_digest(_sign(secret, body), signature):
        return TicketCheck(False, "gate_ticket_invalid", "gate_ticket signature does not verify")

    clock = time.time() if now is None else now
    expires_at = body.get("expires_at")
    issued_at = body.get("issued_at")
    if not isinstance(expires_at, (int, float)) or not isinstance(issued_at, (int, float)):
        return TicketCheck(False, "gate_ticket_malformed", "gate_ticket has no validity window")
    if clock > float(expires_at):
        return TicketCheck(
            False,
            "gate_ticket_expired",
            f"gate_ticket expired {clock - float(expires_at):.1f}s ago",
        )
    if float(issued_at) > clock + _MAX_CLOCK_SKEW_S:
        return TicketCheck(False, "gate_ticket_invalid", "gate_ticket issued in the future")

    expected = {
        "account_id": body.get("account_id"),
        "instance_id": payload.get("instance_id"),
        "strategy_id": payload.get("strategy_id"),
        "instrument": payload.get("instrument"),
        "direction": payload.get("direction"),
    }
    if expected["account_id"] != account_id:
        return TicketCheck(
            False, "gate_ticket_mismatch", f"gate_ticket is for account {expected['account_id']!r}"
        )
    for field, value in expected.items():
        if field == "account_id":
            continue
        if body.get(field) != value:
            return TicketCheck(
                False,
                "gate_ticket_mismatch",
                f"gate_ticket {field}={body.get(field)!r} but the signal says {value!r}",
            )
    if body.get("magic") != payload.get("magic"):
        return TicketCheck(
            False,
            "gate_ticket_mismatch",
            f"gate_ticket magic={body.get('magic')!r} vs {payload.get('magic')!r}",
        )
    if not _close(body.get("lots"), payload.get("lots"), tol=lots_tol):
        return TicketCheck(
            False,
            "gate_ticket_mismatch",
            f"gate_ticket lots={body.get('lots')!r} vs {payload.get('lots')!r}",
        )
    if not _close(body.get("stop_price"), payload.get("stop_price"), tol=price_tol):
        return TicketCheck(
            False,
            "gate_ticket_mismatch",
            f"gate_ticket stop_price={body.get('stop_price')!r} vs {payload.get('stop_price')!r}",
        )
    if not _close(body.get("target_price"), payload.get("target_price"), tol=price_tol):
        return TicketCheck(
            False,
            "gate_ticket_mismatch",
            "gate_ticket target_price="
            f"{body.get('target_price')!r} vs {payload.get('target_price')!r}",
        )
    if int(body.get("ticket_id", -1)) != int(payload.get("ticket_id", -2)):
        return TicketCheck(
            False,
            "gate_ticket_mismatch",
            f"gate_ticket ticket_id={body.get('ticket_id')!r} vs {payload.get('ticket_id')!r}",
        )
    return TicketCheck(True)


__all__ = [
    "DEFAULT_TTL_S",
    "PREFIX",
    "TicketCheck",
    "mint_ticket",
    "verify_ticket",
]
