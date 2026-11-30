"""NewsImporterWinglet — bus interface to news-importer.

Commands (canonical reply on `<topic>.response`, see bus/rpc.py):
  - news.refresh_now              payload: {} → force immediate FTMO pull
  - news.is_restricted            payload: {instrument: str, ts_utc: str}
  - news.request.events           payload: {start_iso, end_iso, restricted_only?,
                                            instrument_filter?} (Phase 6c.3)

Publishes:
  - news.refreshed                payload {n_new, n_updated} (after each successful poll)
  - news.health_critical          payload {reason, consecutive_failures}
                                  (when failure threshold reached → block live entries)
  - logs.audit                    for restriction queries + health changes
  - notify.send                   CRITICAL on health_critical
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from dateutil.parser import isoparse
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from bus.message import MessageEnvelope
from bus.rpc import (
    ERR_BAD_REQUEST,
    ERR_INTERNAL,
    error_payload,
    ok_payload,
    reply_topic,
)
from db.models import NewsDispatchEvent
from modules.symbol_catalog.catalog import SymbolCatalog
from modules.symbol_catalog.ftmo_client import FTMOClient
from winglets.base import BaseWinglet

from .event_store import EventStore
from .manual_overrides import DEFAULT_OVERRIDE_PATH, load_overrides
from .poller import NewsPoller
from .restriction_check import RestrictionChecker

# Phase 7+ (P1) — defaults for restriction-window detection.
# Match the FTMO-strict 70min pre / 30min post window from RestrictionChecker.
NEWS_PRE_WINDOW = timedelta(minutes=70)
NEWS_POST_WINDOW = timedelta(minutes=30)
# Imminent check fires events whose restriction-window has JUST opened
# within the last `IMMINENT_LOOKBACK` of "now". Wide enough to survive
# a missed tick; narrow enough not to re-fire events from hours ago.
IMMINENT_LOOKBACK = timedelta(minutes=5)
IMMINENT_CHECK_INTERVAL_S = 30.0
# How far back the restart-dedup reads the dispatch trail. Only the lookback window
# can re-fire, so a day is generous; the bound keeps the query cheap forever.
DISPATCH_TRAIL_LOOKBACK = timedelta(days=1)

_log = logging.getLogger(__name__)


class NewsImporterWinglet(BaseWinglet):
    name = "news-importer"

    def __init__(
        self,
        *,
        logs_engine: Engine,
        analytics_engine: Engine,
        bus_url: str = "ws://127.0.0.1:7777",
        poll_interval_s: float = 300.0,
        overrides_path: Path = DEFAULT_OVERRIDE_PATH,
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.event_store = EventStore(logs_engine)
        self.analytics_engine = analytics_engine
        self.symbol_catalog = SymbolCatalog(analytics_engine)
        self.checker = RestrictionChecker(
            event_store=self.event_store, symbol_catalog=self.symbol_catalog
        )
        self.ftmo_client = FTMOClient()
        self._overrides_path = overrides_path
        self.poller = NewsPoller(
            ftmo_client=self.ftmo_client,
            event_store=self.event_store,
            overrides_loader=lambda: load_overrides(self._overrides_path),
            poll_interval_s=poll_interval_s,
        )
        # Wire callbacks
        self.poller.on_refresh_success = self._on_refresh_success
        self.poller.on_refresh_failure = self._on_refresh_failure
        self.poller.on_health_critical = self._on_health_critical
        # Phase 7+ (P1) — track which restricted events have already been
        # dispatched as `news.event_imminent.<id>` to avoid double-firing.
        self._dispatched_event_ids: set[str] = set()
        self._imminent_check_task: asyncio.Task | None = None

    async def on_start(self) -> None:
        await self.subscribe("news.refresh_now")
        await self.subscribe("news.is_restricted")
        await self.subscribe("news.request.events")
        # Load symbol catalog so restriction matching works
        self.symbol_catalog.load()
        # A restart inside the imminent window must not re-fire an auto-close for an
        # event this platform already dispatched (audit M7): the in-memory set is
        # seeded from the dispatch trail that lives in analytics.db.
        self._dispatched_event_ids.update(self.load_dispatched_ids())
        await self.poller.start()
        # Phase 7+ (P1): periodic check for events whose no-trade window has
        # just opened. Publishes news.event_imminent.<id> once per event.
        self._imminent_check_task = asyncio.create_task(
            self._imminent_check_loop(), name=f"{self.name}-imminent-check"
        )

    async def on_stop(self) -> None:
        if self._imminent_check_task is not None:
            self._imminent_check_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._imminent_check_task
            self._imminent_check_task = None
        await self.poller.stop()

    async def on_message(self, envelope: MessageEnvelope) -> None:
        if envelope.topic == "news.refresh_now":
            await self._handle_refresh(envelope)
        elif envelope.topic == "news.is_restricted":
            await self._handle_restriction_query(envelope)
        elif envelope.topic == "news.request.events":
            await self._handle_events_query(envelope)

    # ---------- Handlers ----------

    async def _handle_refresh(self, envelope: MessageEnvelope) -> None:
        topic = reply_topic(envelope.topic)
        cid = envelope.correlation_id
        try:
            n_new, n_updated = await self.poller.refresh_now()
            await self.publish(
                topic,
                ok_payload({"n_new": n_new, "n_updated": n_updated}, correlation_id=cid),
                correlation_id=cid,
            )
        except Exception as e:  # noqa: BLE001
            await self.publish(
                topic,
                error_payload(ERR_INTERNAL, str(e), correlation_id=cid),
                correlation_id=cid,
            )

    async def _handle_events_query(self, envelope: MessageEnvelope) -> None:
        """Canonical events query for the Calendar UI tab.

        Request topic: news.request.events
        Response topic: news.request.events.response
        """
        cid = envelope.correlation_id
        response_topic = reply_topic(envelope.topic)

        p = envelope.payload or {}
        try:
            start = self._parse_iso(p.get("start_iso"))
            end = self._parse_iso(p.get("end_iso"))
        except ValueError as e:
            await self.publish(
                response_topic,
                error_payload(ERR_BAD_REQUEST, str(e), correlation_id=cid),
                correlation_id=cid,
            )
            return
        if start is None or end is None:
            await self.publish(
                response_topic,
                error_payload(
                    ERR_BAD_REQUEST,
                    "start_iso + end_iso required",
                    correlation_id=cid,
                ),
                correlation_id=cid,
            )
            return

        restricted_only = bool(p.get("restricted_only", False))
        instrument_filter = p.get("instrument_filter")  # currency code, case-insensitive

        try:
            rows = self.event_store.get_events_in_window(
                start=start, end=end, restricted_only=restricted_only
            )
        except Exception as e:  # noqa: BLE001
            await self.publish(
                response_topic,
                error_payload(ERR_INTERNAL, str(e), correlation_id=cid),
                correlation_id=cid,
            )
            return

        if instrument_filter:
            needle = instrument_filter.strip().upper()
            rows = [r for r in rows if needle in r.instrument_raw.upper()]

        result = [
            {
                "ts_utc": r.ts_utc.isoformat(),
                "title": r.title,
                "instrument_raw": r.instrument_raw,
                "impact": r.impact,
                "restriction": r.restriction,
                "event_type": r.event_type,
                "forecast": r.forecast,
                "previous": r.previous,
                "actual": r.actual,
            }
            for r in rows
        ]
        await self.publish(
            response_topic, ok_payload(result, correlation_id=cid), correlation_id=cid
        )

    @staticmethod
    def _parse_iso(v) -> datetime | None:  # noqa: ANN001
        if v is None:
            return None
        try:
            dt = isoparse(v)
        except (ValueError, TypeError) as e:
            raise ValueError(f"bad iso datetime: {v!r}") from e
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)

    async def _handle_restriction_query(self, envelope: MessageEnvelope) -> None:
        cid = envelope.correlation_id
        response_topic = reply_topic(envelope.topic)
        payload = envelope.payload or {}
        instrument = payload.get("instrument")
        ts_str = payload.get("ts_utc")
        if not instrument or not ts_str:
            await self.publish(
                response_topic,
                error_payload(ERR_BAD_REQUEST, "instrument + ts_utc required", correlation_id=cid),
                correlation_id=cid,
            )
            return

        try:
            when = isoparse(ts_str)
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            when = when.astimezone(UTC)
        except (ValueError, TypeError) as e:
            await self.publish(
                response_topic,
                error_payload(ERR_BAD_REQUEST, f"bad ts_utc: {e}", correlation_id=cid),
                correlation_id=cid,
            )
            return

        result = self.checker.is_restricted_at(instrument, when)
        await self.publish(
            response_topic,
            ok_payload(
                {
                    "is_restricted": result.is_restricted,
                    "instrument": instrument,
                    "when": when.isoformat(),
                    "matching_events": [
                        {
                            "title": ev.title,
                            "ts_utc": ev.ts_utc.isoformat(),
                            "instrument_raw": ev.instrument_raw,
                            "impact": ev.impact,
                        }
                        for ev in result.matching_events
                    ],
                },
                correlation_id=cid,
            ),
            correlation_id=cid,
        )

    # ---------- Poller callbacks ----------

    async def _on_refresh_success(self, n_new: int, n_updated: int) -> None:
        await self.publish(
            "news.refreshed",
            {"n_new": n_new, "n_updated": n_updated, "ts_utc": datetime.now(tz=UTC).isoformat()},
        )

    async def _on_refresh_failure(self, reason: str, consecutive: int) -> None:
        await self._publish_audit(
            action_type="NEWS_REFRESH_FAILED",
            severity="warn",
            target=None,
            context={"reason": reason, "consecutive_failures": consecutive},
        )

    async def _on_health_critical(self) -> None:
        await self.publish(
            "news.health_critical",
            {
                "reason": self.poller.last_failure_reason,
                "consecutive_failures": self.poller.consecutive_failures,
            },
        )
        await self._publish_audit(
            action_type="NEWS_HEALTH_CRITICAL",
            severity="critical",
            target=None,
            context={
                "consecutive_failures": self.poller.consecutive_failures,
                "last_failure_reason": self.poller.last_failure_reason,
            },
        )
        await self.publish(
            "notify.send",
            {
                "severity": "critical",
                "title": "News importer health CRITICAL",
                "body": (
                    f"FTMO calendar unreachable for {self.poller.consecutive_failures} "
                    f"consecutive polls. Last error: {self.poller.last_failure_reason}.\n"
                    "Live entries should be blocked until restored."
                ),
                "source": self.name,
            },
        )

    # ---------- Audit helper ----------

    async def _publish_audit(
        self,
        *,
        action_type: str,
        severity: str,
        target: str | None,
        context: dict,
    ) -> None:
        await self.publish(
            "logs.audit",
            {
                "action_category": "system",
                "action_type": action_type,
                "severity": severity,
                "actor": "system",
                "target": target,
                "context_json": context,
            },
        )

    # ---------- Imminent-event dispatch (Phase 7+ P1) ----------

    async def _imminent_check_loop(self) -> None:
        """Background task: every N seconds, fire any restricted events whose
        no-trade window has just opened. Publish topic news.event_imminent.<id>
        once per event. Subscribers (paper-trader, orchestrator, broker-bridge)
        handle the auto-close + on_news_event dispatch.
        """
        try:
            while True:
                try:
                    await self.dispatch_imminent_now()
                except Exception as e:  # noqa: BLE001 — observability tier
                    _log.warning("imminent_check failed: %s", e)
                await asyncio.sleep(IMMINENT_CHECK_INTERVAL_S)
        except asyncio.CancelledError:
            raise

    async def dispatch_imminent_now(self) -> int:
        """Find restricted events whose `restriction_window_start` is within
        [now - IMMINENT_LOOKBACK, now] AND not yet dispatched. Publish each.

        Returns count of events newly dispatched this call.

        Idempotent across calls and across restarts — every event is dispatched at
        most once: the trail row is written BEFORE the publish, and a fresh process
        seeds its set from that trail (`load_dispatched_ids`). If the publish fails
        we still do not re-fire: a missed auto-close is recoverable, a second one
        closes a position twice.
        """
        now = datetime.now(tz=UTC)
        # Restriction window OPEN = event.ts_utc - NEWS_PRE_WINDOW.
        # We want events whose window-open just happened: now - lookback < window_open <= now
        # i.e. now < event.ts_utc - NEWS_PRE_WINDOW + lookback AND event.ts_utc - NEWS_PRE_WINDOW <= now
        # i.e. now + NEWS_PRE_WINDOW - lookback < event.ts_utc <= now + NEWS_PRE_WINDOW
        scan_start = now + NEWS_PRE_WINDOW - IMMINENT_LOOKBACK
        scan_end = now + NEWS_PRE_WINDOW

        events = self.event_store.get_events_in_window(
            start=scan_start, end=scan_end, restricted_only=True
        )

        dispatched = 0
        for ev in events:
            event_id = self._event_id_for(ev)
            if event_id in self._dispatched_event_ids:
                continue
            window_start = ev.ts_utc - NEWS_PRE_WINDOW
            window_end = ev.ts_utc + NEWS_POST_WINDOW
            currencies = self._parse_currencies(ev.instrument_raw)
            payload = {
                "event_id": event_id,
                "event_name": ev.title,
                "impact": ev.impact,
                "currencies": currencies,
                "scheduled_at": ev.ts_utc.isoformat(),
                "restriction_window_start": window_start.isoformat(),
                "restriction_window_end": window_end.isoformat(),
                "is_restricted": True,
            }
            # Trail first, publish second: the row is what a restart reads to decide
            # it already acted, so it must exist before anyone can observe the event.
            self._write_dispatch_audit_row(
                event_id=event_id,
                event=ev,
                currencies=currencies,
                window_start=window_start,
                window_end=window_end,
            )
            self._dispatched_event_ids.add(event_id)
            topic = f"news.event_imminent.{event_id}"
            try:
                await self.publish(topic, payload)
                dispatched += 1
                await self._publish_audit(
                    action_type="NEWS_EVENT_IMMINENT_DISPATCHED",
                    severity="info",
                    target=event_id,
                    context={
                        "event_name": ev.title,
                        "scheduled_at": ev.ts_utc.isoformat(),
                        "currencies": currencies,
                    },
                )
            except Exception as e:  # noqa: BLE001
                _log.warning("Failed to dispatch imminent event %s: %s", event_id, e)
        return dispatched

    def load_dispatched_ids(self) -> set[str]:
        """Event ids this platform already dispatched (from the analytics trail).

        Bounded by DISPATCH_TRAIL_LOOKBACK: only an event inside the imminent window
        can re-fire, so older rows are not worth the read. A DB failure returns an
        empty set — the winglet keeps working, and the in-memory set still dedupes
        within this process' lifetime.
        """
        since = datetime.now(tz=UTC) - DISPATCH_TRAIL_LOOKBACK
        try:
            with Session(self.analytics_engine) as session:
                rows = (
                    session.execute(
                        select(NewsDispatchEvent.event_id).where(
                            NewsDispatchEvent.instance_id.is_(None),
                            NewsDispatchEvent.action_taken == "event_dispatched",
                            NewsDispatchEvent.scheduled_at >= since.replace(tzinfo=None),
                        )
                    )
                    .scalars()
                    .all()
                )
        except Exception as e:  # noqa: BLE001 — analytics is observability tier
            _log.warning("could not read the news dispatch trail: %s", e)
            return set()
        return {str(row) for row in rows}

    def _write_dispatch_audit_row(
        self,
        *,
        event_id: str,
        event,  # noqa: ANN001 — EconomicEvent
        currencies: list[str],
        window_start: datetime,
        window_end: datetime,
    ) -> None:
        """Write the event-level NewsDispatchEvent row to analytics.db.
        instance_id=None marks this as the event-level (parent) row.
        """
        try:
            with Session(self.analytics_engine) as session:
                session.add(
                    NewsDispatchEvent(
                        event_id=event_id,
                        event_name=event.title,
                        impact=event.impact or "",
                        currencies_csv=",".join(currencies),
                        scheduled_at=event.ts_utc,
                        restriction_window_start=window_start,
                        restriction_window_end=window_end,
                        instance_id=None,
                        account_id=None,
                        action_taken="event_dispatched",
                        details_json={"event_title": event.title},
                    )
                )
                session.commit()
        except Exception as e:  # noqa: BLE001 — analytics is observability tier
            _log.warning("Failed to write NewsDispatchEvent row for %s: %s", event_id, e)

    @staticmethod
    def _event_id_for(ev) -> str:  # noqa: ANN001 — EconomicEvent row
        """Stable event_id: the row's primary key.

        The previous id hashed (minute, first 40 chars of the title, instrument) —
        two events sharing those collided, and a title edit gave the same event a new
        id (a second dispatch). An upsert keeps the row, so the PK is unique and
        survives FTMO's forecast/actual updates (audit M8).
        """
        return str(ev.id)

    @staticmethod
    def _parse_currencies(instrument_raw: str) -> list[str]:
        """Parse instrument_raw into a list of currency codes.

        FTMO events have `instrument_raw` like "USD", "EUR", or sometimes
        "EUR USD" for events that affect multiple currencies. Split + upper.
        """
        if not instrument_raw:
            return []
        # Split on common separators
        parts = []
        for chunk in instrument_raw.replace(",", " ").split():
            chunk = chunk.strip().upper()
            if chunk:
                parts.append(chunk)
        return parts
