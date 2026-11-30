"""Polling loop — periodic FTMO /economic-calendar refresh.

Every poll_interval_s seconds, fetch the rolling 14-day window
(now - 1d  to  now + 13d) and upsert events into the store.

Health tracking:
  - Successful poll → reset consecutive failure count
  - Failed poll → increment count
  - Threshold reached → publish CRITICAL health status (caller decides
    how to react; doctrine §16.4 says fail-closed for live)

Manual overrides are applied AFTER each FTMO refresh: verified_events
upserted as if they came from FTMO; ignored_events get filtered out
of the pull before upsert.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from modules.symbol_catalog.ftmo_client import FTMOClient, FTMOError

from .event_store import EventStore
from .manual_overrides import ManualOverrides

_log = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL_S = 300.0  # 5 min
DEFAULT_LOOKBACK_DAYS = 1
DEFAULT_LOOKAHEAD_DAYS = 13
DEFAULT_FAILURE_THRESHOLD = 3


class NewsPoller:
    """Async polling loop. Owned by NewsImporterWinglet."""

    def __init__(
        self,
        *,
        ftmo_client: FTMOClient,
        event_store: EventStore,
        overrides_loader: Callable[[], ManualOverrides] | None = None,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        lookback_days: int = DEFAULT_LOOKBACK_DAYS,
        lookahead_days: int = DEFAULT_LOOKAHEAD_DAYS,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
    ) -> None:
        self.ftmo_client = ftmo_client
        self.event_store = event_store
        self.overrides_loader = overrides_loader or (lambda: ManualOverrides())
        self.poll_interval_s = poll_interval_s
        self.lookback_days = lookback_days
        self.lookahead_days = lookahead_days
        self.failure_threshold = failure_threshold

        self._task: asyncio.Task | None = None  # type: ignore[type-arg]
        self._stop_event = asyncio.Event()
        self.consecutive_failures: int = 0
        self.last_success_at: datetime | None = None
        self.last_failure_at: datetime | None = None
        self.last_failure_reason: str | None = None

        # Callbacks (winglet wires these to bus publishes)
        self.on_refresh_success: Callable[[int, int], Awaitable[None]] | None = None
        # signature: (n_new, n_updated) -> None
        self.on_refresh_failure: Callable[[str, int], Awaitable[None]] | None = None
        # signature: (reason, consecutive_failures) -> None
        self.on_health_critical: Callable[[], Awaitable[None]] | None = None
        # signature: () -> None  — fired once when threshold first reached

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._loop(), name="news-poller")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    async def refresh_now(self) -> tuple[int, int]:
        """Force an immediate refresh. Used by bus 'news.refresh_now'."""
        return await self._do_one_refresh()

    async def _loop(self) -> None:
        # Refresh once immediately so we have data on startup
        try:
            await self._do_one_refresh()
        except Exception as e:  # noqa: BLE001
            _log.warning("Initial refresh failed: %s", e)

        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval_s)
            except TimeoutError:
                pass
            else:
                break  # stop signaled

            try:
                await self._do_one_refresh()
            except Exception as e:  # noqa: BLE001
                _log.exception("Refresh loop error: %s", e)

    async def _do_one_refresh(self) -> tuple[int, int]:
        """One refresh cycle: fetch + upsert + apply manual overrides."""
        now = datetime.now(tz=UTC)
        date_from = now - timedelta(days=self.lookback_days)
        date_to = now + timedelta(days=self.lookahead_days)

        try:
            events = await self.ftmo_client.fetch_calendar_chunked(
                date_from=date_from, date_to=date_to
            )
        except FTMOError as e:
            await self._record_failure(str(e))
            return 0, 0
        except Exception as e:  # noqa: BLE001
            await self._record_failure(f"unexpected: {e}")
            return 0, 0

        # Apply manual overrides
        overrides = self.overrides_loader()

        # Filter ignored events out of the FTMO pull.
        # A single unparseable date must not abort the whole refresh (audit M9):
        # EventStore already skips such rows, so the filter must too.
        if overrides.ignored_events:
            kept = []
            for e in events:
                try:
                    ts = self._parse_event_ts(e.date)
                except (ValueError, TypeError) as exc:
                    _log.warning(
                        "Skipping event with unparseable date in ignore-filter: %r (%s)",
                        e.date,
                        exc,
                    )
                    continue
                if not overrides.is_ignored(title=e.title, ts_utc=ts):
                    kept.append(e)
            events = kept

        # Append verified events as if they came from FTMO
        events.extend(overrides.verified_events)

        n_new, n_updated = self.event_store.upsert_events(events)

        # Reset failure tracking
        was_in_failure = self.consecutive_failures >= self.failure_threshold
        self.consecutive_failures = 0
        self.last_success_at = now

        if self.on_refresh_success is not None:
            try:
                await self.on_refresh_success(n_new, n_updated)
            except Exception as e:  # noqa: BLE001
                _log.warning("on_refresh_success raised: %s", e)

        if was_in_failure:
            _log.info("News-importer recovered after failure streak")

        return n_new, n_updated

    async def _record_failure(self, reason: str) -> None:
        self.consecutive_failures += 1
        self.last_failure_at = datetime.now(tz=UTC)
        self.last_failure_reason = reason
        _log.warning(
            "News refresh failed (%d/%d): %s",
            self.consecutive_failures,
            self.failure_threshold,
            reason,
        )
        if self.on_refresh_failure is not None:
            try:
                await self.on_refresh_failure(reason, self.consecutive_failures)
            except Exception as e:  # noqa: BLE001
                _log.warning("on_refresh_failure raised: %s", e)
        if (
            self.consecutive_failures == self.failure_threshold
            and self.on_health_critical is not None
        ):
            try:
                await self.on_health_critical()
            except Exception as e:  # noqa: BLE001
                _log.warning("on_health_critical raised: %s", e)

    @staticmethod
    def _parse_event_ts(s: str) -> datetime:
        from dateutil.parser import isoparse

        dt = isoparse(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)

    def health_status(self) -> dict:
        """Snapshot for diagnostics."""
        return {
            "consecutive_failures": self.consecutive_failures,
            "threshold": self.failure_threshold,
            "is_healthy": self.consecutive_failures < self.failure_threshold,
            "last_success_at": self.last_success_at.isoformat() if self.last_success_at else None,
            "last_failure_at": self.last_failure_at.isoformat() if self.last_failure_at else None,
            "last_failure_reason": self.last_failure_reason,
        }
