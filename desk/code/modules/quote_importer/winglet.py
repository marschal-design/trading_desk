"""QuoteImporterWinglet — synthesize + publish bid/ask quotes.

Phase 7+ (sub-phase 7d) — synthetic path only. Subscribes candles and
emits one Quote per candle close. Per-minute aggregation writes to
analytics.db.quote_aggregates.

Bus topic: `quote.<instrument>` with payload matching `Quote` dataclass
(bid, ask, spread, spread_pips, timestamp ISO, source).

Subscribers: PaperTraderWinglet + BusAccountHandle cache latest for spread
checks (wiring in 7e — this sub-phase just publishes + writes aggregates).

### Live path (deferred)

MT5 SymbolInfoTick polling per (broker, instrument) is the live path. Not
built here — deferred to Phase 8 broker bridge. The publish topic stays
the same so downstream subscribers don't change.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from bus.message import MessageEnvelope
from db.models import QuoteAggregate
from modules.candle_importer.models import Bar, Timeframe
from modules.paper_trader.cost_model import CostModel
from winglets.base import BaseWinglet

from .models import Quote
from .synth import synth_quote_from_candle

_log = logging.getLogger(__name__)

AGGREGATE_FLUSH_INTERVAL_S = 60.0


@dataclass
class _MinuteBucket:
    """In-progress per-minute aggregation state."""

    instrument: str
    minute_utc: datetime
    source: str
    open_bid: float
    open_ask: float
    spreads: list[float]

    def add(self, q: Quote) -> None:
        self.spreads.append(q.spread)

    def to_row(self) -> QuoteAggregate:
        n = len(self.spreads)
        return QuoteAggregate(
            instrument=self.instrument,
            minute_utc=self.minute_utc,
            source=self.source,
            open_bid=self.open_bid,
            open_ask=self.open_ask,
            avg_spread=sum(self.spreads) / n if n else 0.0,
            max_spread=max(self.spreads) if self.spreads else 0.0,
            min_spread=min(self.spreads) if self.spreads else 0.0,
            sample_count=n,
        )


class QuoteImporterWinglet(BaseWinglet):
    """Synth quote publisher + per-minute aggregator.

    Constructor params:
        analytics_engine: SQLAlchemy Engine for analytics.db (aggregates).
        cost_model: CostModel for synthetic spread lookup.
        bus_url: standard bus URL.
        flush_interval_s: how often to flush completed minute buckets
                          (default 60s). Lower for tests.
    """

    name = "quote-importer"

    def __init__(
        self,
        *,
        analytics_engine: Engine,
        cost_model: CostModel,
        bus_url: str = "ws://127.0.0.1:7777",
        flush_interval_s: float = AGGREGATE_FLUSH_INTERVAL_S,
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.analytics_engine = analytics_engine
        self.cost_model = cost_model
        self.flush_interval_s = flush_interval_s
        # Per-(instrument, source) current minute bucket. New bucket starts
        # when a quote arrives in a different minute; the old bucket gets
        # flushed by the periodic loop (or immediately at the boundary).
        self._buckets: dict[tuple[str, str], _MinuteBucket] = {}
        self._flush_task: asyncio.Task | None = None
        # Deferred-publish queue — sync handler enqueues, async drain publishes
        self._publish_queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
        self._publisher_task: asyncio.Task | None = None

    async def on_start(self) -> None:
        await self.subscribe("candles.**")
        self._publisher_task = asyncio.create_task(
            self._publisher_loop(), name=f"{self.name}-publisher"
        )
        self._flush_task = asyncio.create_task(self._flush_loop(), name=f"{self.name}-flush")

    async def on_stop(self) -> None:
        for task in (self._publisher_task, self._flush_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._publisher_task = None
        self._flush_task = None
        # Final flush: persist remaining buckets so we don't lose the last partial minute
        self._flush_all_completed(force_all=True)

    async def on_message(self, envelope: MessageEnvelope) -> None:
        if envelope.topic.startswith("candles."):
            self._handle_candle(envelope.payload)

    # ---------- Bus handler ----------

    def _handle_candle(self, payload: dict) -> None:
        try:
            bar = self._bar_from_payload(payload)
        except (KeyError, ValueError, TypeError) as e:
            _log.warning("malformed candle payload: %s", e)
            return
        quote = synth_quote_from_candle(bar, self.cost_model)
        self._enqueue_publish(
            f"quote.{quote.instrument}",
            self._quote_to_payload(quote),
        )
        self._update_bucket(quote)

    # ---------- Bucket management ----------

    def _update_bucket(self, quote: Quote) -> None:
        """Aggregate a quote into its (instrument, source) minute bucket.

        If a new minute boundary is crossed, the old bucket is flushed first.
        """
        minute = self._minute_of(quote.timestamp)
        key = (quote.instrument, quote.source)
        current = self._buckets.get(key)
        if current is None or current.minute_utc != minute:
            # Flush the prior bucket (if any) — boundary crossed
            if current is not None:
                self._persist_bucket(current)
            # Start a fresh bucket
            current = _MinuteBucket(
                instrument=quote.instrument,
                minute_utc=minute,
                source=quote.source,
                open_bid=quote.bid,
                open_ask=quote.ask,
                spreads=[],
            )
            self._buckets[key] = current
        current.add(quote)

    def _flush_all_completed(self, *, force_all: bool = False) -> None:
        """Persist buckets whose minute is now in the past.

        Args:
            force_all: if True, flush every bucket regardless of age (used
                       at shutdown).
        """
        now_minute = self._minute_of(datetime.now(tz=UTC))
        for key in list(self._buckets.keys()):
            bucket = self._buckets[key]
            if force_all or bucket.minute_utc < now_minute:
                self._persist_bucket(bucket)
                del self._buckets[key]

    def _persist_bucket(self, bucket: _MinuteBucket) -> None:
        """Write a completed bucket to analytics.db.

        Failures are logged + swallowed (analytics is observability tier).
        """
        if not bucket.spreads:
            return
        try:
            with Session(self.analytics_engine) as session:
                session.add(bucket.to_row())
                session.commit()
        except Exception as e:  # noqa: BLE001
            _log.warning(
                "Failed to persist QuoteAggregate for %s @ %s: %s",
                bucket.instrument,
                bucket.minute_utc,
                e,
            )

    async def _flush_loop(self) -> None:
        """Background: flush completed buckets every flush_interval_s."""
        try:
            while True:
                await asyncio.sleep(self.flush_interval_s)
                self._flush_all_completed()
        except asyncio.CancelledError:
            raise

    # ---------- Helpers ----------

    @staticmethod
    def _minute_of(ts: datetime) -> datetime:
        """Truncate timestamp to whole minute (UTC)."""
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        return ts.replace(second=0, microsecond=0).astimezone(UTC)

    @staticmethod
    def _quote_to_payload(quote: Quote) -> dict:
        return {
            "instrument": quote.instrument,
            "bid": quote.bid,
            "ask": quote.ask,
            "spread": quote.spread,
            "spread_pips": quote.spread_pips,
            "timestamp": quote.timestamp.isoformat(),
            "source": quote.source,
        }

    @staticmethod
    def _bar_from_payload(payload: dict) -> Bar:
        open_time = payload["open_time_utc"]
        if isinstance(open_time, str):
            open_time = datetime.fromisoformat(open_time)
        if open_time.tzinfo is None:
            open_time = open_time.replace(tzinfo=UTC)
        tf_raw = payload["timeframe"]
        timeframe = Timeframe(tf_raw) if isinstance(tf_raw, str) else tf_raw
        return Bar(
            symbol=payload["symbol"],
            timeframe=timeframe,
            open_time_utc=open_time,
            open=float(payload["open"]),
            high=float(payload["high"]),
            low=float(payload["low"]),
            close=float(payload["close"]),
            volume=float(payload.get("volume", 0.0)),
            source=payload.get("source", "bus"),
        )

    def _enqueue_publish(self, topic: str, payload: dict) -> None:
        try:
            self._publish_queue.put_nowait((topic, payload))
        except asyncio.QueueFull:
            _log.warning("quote-importer publish queue full; dropping %s", topic)

    async def _publisher_loop(self) -> None:
        try:
            while True:
                topic, payload = await self._publish_queue.get()
                try:
                    await self.publish(topic, payload)
                except Exception as e:  # noqa: BLE001
                    _log.warning("quote-importer publish failed for %s: %s", topic, e)
        except asyncio.CancelledError:
            raise

    # ---------- Live path (deferred to Phase 8 broker bridge) ----------

    def _handle_mt5_tick(self, broker: str, account_id: str, tick) -> None:  # noqa: ANN001
        """Process an MT5 SymbolInfoTick for live/demo accounts.

        🚧 PLANNED — Phase 8 broker bridge. Implementation will:
          1. Build a Quote from the tick (bid=tick.bid, ask=tick.ask,
             spread = ask - bid, source = f"mt5_{account_id}")
          2. Call self._enqueue_publish(f"quote.{tick.symbol}", payload) —
             same topic + payload contract as the synth path so subscribers
             don't change
          3. Call self._update_bucket(quote) for per-minute aggregation

        Wiring: Phase 8 BrokerBridge calls this for each tick polled from
        the broker's MT5 connection (~10Hz). Currently raises so any
        accidental call in v1 is loud.
        """
        raise NotImplementedError(
            "MT5 live tick path deferred to Phase 8 broker bridge. "
            "See docstring + PLATFORM_PRIMITIVES.md §8.1."
        )

    # ---------- Test introspection ----------

    def get_bucket(self, instrument: str, source: str) -> _MinuteBucket | None:
        """For tests — read-only access to current in-progress bucket."""
        return self._buckets.get((instrument, source))
