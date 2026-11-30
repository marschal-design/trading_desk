"""PropDemoManagerWinglet — bus-cache pattern for the compliance gate.

Per BUS_TOPICS.md, the manager needs three pieces of live state for its
gate-check (`is_action_allowed`):
  - account snapshots → subscribe `account.state.<account_id>` per account
  - crisis flag → subscribe `crisis.<mode>` (any mode = locked)
  - news restrictions → injected RestrictionChecker (Phase 6a keeps direct
    DB access; future could subscribe `news.event.<instrument>` for live
    cache updates)

The winglet wraps a regular PropDemoManager and supplies it with cache-
backed `state_lookup` + `crisis_check` callables. Other modules can
publish `gate.check.request.<correlation_id>` (Phase 6a not wired — kept
in-process for now); the cache subscription is the bus-side win.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from bus.message import MessageEnvelope
from winglets.base import BaseWinglet

from .manager import PropDemoManager
from .rules import ComplianceRules

if TYPE_CHECKING:
    from modules.account_state.models import AccountSnapshot
    from modules.news_importer.restriction_check import RestrictionChecker

_log = logging.getLogger(__name__)


class PropDemoManagerWinglet(BaseWinglet):
    """Wraps PropDemoManager + maintains a bus-fed snapshot cache.

    Subscribes to `account.state.*` for each configured account_id and
    `crisis.*` for the crisis flag. The bound PropDemoManager uses
    closures that read the cache state.

    The crisis flag is seeded from the persistent `crisis.lock` at boot and
    re-checked on every gate call, so a restart during a crisis cannot silently
    re-open trading.
    """

    name = "prop-demo-manager"

    def __init__(
        self,
        *,
        rules: ComplianceRules,
        restriction_checker: RestrictionChecker | None,
        account_ids: list[str] | None = None,
        bus_url: str = "ws://127.0.0.1:7777",
        stale_snapshot_seconds: float = 20.0,
        initial_balance_by_account: dict[str, float] | None = None,
        crisis_gate: object | None = None,  # CrisisGate (duck-typed: is_locked())
    ) -> None:
        super().__init__(bus_url=bus_url)
        self._snapshot_cache: dict[str, AccountSnapshot] = {}
        self._crisis_active: bool = False
        self._crisis_gate = crisis_gate
        # Config-first total-DD anchor map (account_id → nominal funded balance).
        # Empty/missing → the gate falls back to observed equity (see manager).
        self._initial_balance_by_account = dict(initial_balance_by_account or {})
        # account_ids=None → subscribe the wildcard `account.state.**` and cache
        # ANY account's snapshots (Phase 9.C: robust to accounts added later via
        # spawn/reconcile, no pre-known list needed). A concrete list subscribes
        # per-id (legacy / test-scoped behavior).
        self.account_ids = list(account_ids) if account_ids is not None else None

        self.manager = PropDemoManager(
            rules=rules,
            restriction_checker=restriction_checker,
            state_lookup=self._cache_lookup,
            crisis_check=self._is_crisis_active,
            stale_snapshot_seconds=stale_snapshot_seconds,
            initial_balance_lookup=self._initial_balance_lookup,
        )

    async def on_start(self) -> None:
        # A lock left behind by a previous run is authoritative: the gate must
        # boot closed, not wait for an event that already happened.
        if self._crisis_gate is not None:
            self._crisis_active = bool(self._crisis_gate.is_locked())
            if self._crisis_active:
                _log.warning("prop-demo-manager: crisis.lock present at boot — new entries blocked")
        if self.account_ids is None:
            await self.subscribe("account.state.**")
        else:
            for acct_id in self.account_ids:
                await self.subscribe(f"account.state.{acct_id}")
        # Crisis bus topic pattern uses `crisis.<mode>` per BUS_TOPICS.md.
        # `crisis.activated` is the event the crisis module always publishes
        # (kill_all / kick_credentials / nuclear all lock new entries).
        await self.subscribe("crisis.kill_all")
        await self.subscribe("crisis.kick_credentials")
        await self.subscribe("crisis.nuclear")
        await self.subscribe("crisis.activated")
        await self.subscribe("crisis.cleared")
        # Phase 10.G: live anchor edits from the config UI.
        await self.subscribe("account.config.updated.**")

    async def on_stop(self) -> None:
        pass

    async def on_message(self, envelope: MessageEnvelope) -> None:
        topic = envelope.topic
        if topic.startswith("account.config.updated."):
            self._handle_account_config_updated(envelope.payload)
        elif topic.startswith("account.state."):
            self._handle_account_state(topic, envelope.payload)
        elif topic.startswith("crisis."):
            self._handle_crisis(topic)

    # ---------- Cache lookups exposed to PropDemoManager ----------

    def _cache_lookup(self, account_id: str) -> AccountSnapshot | None:
        return self._snapshot_cache.get(account_id)

    def _is_crisis_active(self) -> bool:
        """True while a crisis is active OR the persistent lock is on disk.

        The file check makes the switch survive a restart and covers the
        `kick_credentials` mode, which writes the lock without publishing
        `crisis.kill_all`.
        """
        if self._crisis_gate is not None:
            try:
                if self._crisis_gate.is_locked():
                    return True
            except Exception as e:  # noqa: BLE001 — fail closed on a broken gate
                _log.warning("crisis gate check failed (%s) — treating as locked", e)
                return True
        return self._crisis_active

    def _initial_balance_lookup(self, account_id: str) -> float | None:
        return self._initial_balance_by_account.get(account_id)

    def _handle_account_config_updated(self, payload: dict) -> None:
        """10.G: live-apply an edited total-DD anchor (initial_balance_usd) so the
        gate uses the new floor without a brain restart."""
        account_id = payload.get("account_id")
        ib = payload.get("initial_balance_usd")
        if account_id and ib is not None:
            try:
                self._initial_balance_by_account[account_id] = float(ib)
            except (TypeError, ValueError):
                _log.warning("account.config.updated %s: invalid initial_balance_usd", account_id)

    # ---------- Cache updates from bus events ----------

    def _handle_account_state(self, topic: str, payload: dict) -> None:
        """Rehydrate AccountSnapshot dataclass from JSON payload."""
        from modules.account_state.models import snapshot_from_payload

        try:
            snap = snapshot_from_payload(payload)
        except (KeyError, ValueError) as e:
            _log.warning("malformed %s payload: %s", topic, e)
            return
        self._snapshot_cache[snap.account_id] = snap

    def _handle_crisis(self, topic: str) -> None:
        # crisis.cleared resets the flag; anything else locks.
        if topic == "crisis.cleared":
            self._crisis_active = False
        else:
            self._crisis_active = True
