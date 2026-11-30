"""CandleImporterWinglet — bus interface for live candle distribution.

Per BUS_TOPICS.md:
  - PUBLISHES `candles.<instrument>.<timeframe>` on each new bar close
  - SUBSCRIBES `candles.request_historical` (correlation_id pattern)
    for on-demand historical pulls — Phase 7+ adds this; for now we keep
    the publish-only path that strategy-orchestrator + paper-trader need.

One winglet per broker type. Wraps an MT5LiveBridge (live source) +
optionally a CandleGateway (gateway path for historical requests).

The instruments + timeframes to subscribe are passed in via `subscriptions`
list. Future iteration: load this from a config table so the UI can add
streams dynamically.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass

from bus.message import MessageEnvelope
from winglets.base import BaseWinglet

from .models import Bar, Timeframe
from .sources.mt5_live import MT5LiveBridge

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CandleSubscription:
    instrument: str
    timeframe: Timeframe


class CandleImporterWinglet(BaseWinglet):
    """One winglet per broker type. Subscribes to a live source +
    publishes new bars on the bus.
    """

    def __init__(
        self,
        *,
        live_source: MT5LiveBridge,
        subscriptions: list[CandleSubscription],
        broker_id: str = "default",
        bus_url: str = "ws://127.0.0.1:7777",
    ) -> None:
        self.name = f"candle-importer-{broker_id}"
        super().__init__(bus_url=bus_url)
        self.live_source = live_source
        self.subscriptions = list(subscriptions)
        self._publish_queue: asyncio.Queue[Bar] = asyncio.Queue()
        self._publisher_task: asyncio.Task | None = None

    async def on_start(self) -> None:
        # Boot live connection + register callbacks for each subscription
        self.live_source.ensure_connected()
        self._publisher_task = asyncio.create_task(
            self._publisher_loop(), name=f"{self.name}-publisher"
        )
        for sub in self.subscriptions:
            await self.live_source.subscribe_live(
                symbol=sub.instrument,
                timeframe=sub.timeframe,
                callback=self._on_bar_async,
            )

    async def on_stop(self) -> None:
        await self.live_source.stop_polling()
        self.live_source.close()
        if self._publisher_task is not None:
            self._publisher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._publisher_task
            self._publisher_task = None

    async def on_message(self, envelope: MessageEnvelope) -> None:
        # Phase 6a: publish-only. Historical request handling deferred.
        pass

    # ---------- Internals ----------

    async def _on_bar_async(self, bar: Bar) -> None:
        """MT5LiveBridge callback signature is async — we enqueue + return."""
        try:
            self._publish_queue.put_nowait(bar)
        except asyncio.QueueFull:
            _log.warning(
                "candle publish queue full for %s %s, dropping",
                bar.symbol,
                bar.timeframe,
            )

    async def _publisher_loop(self) -> None:
        try:
            while True:
                bar = await self._publish_queue.get()
                topic = f"candles.{bar.symbol}.{bar.timeframe.value}"
                try:
                    await self.publish(topic, _bar_to_payload(bar))
                except Exception as e:  # noqa: BLE001
                    _log.warning("publish %s failed: %s", topic, e)
        except asyncio.CancelledError:
            raise


def _bar_to_payload(bar: Bar) -> dict:
    return {
        "symbol": bar.symbol,
        "timeframe": bar.timeframe.value,
        "open_time_utc": bar.open_time_utc.isoformat(),
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
        "source": bar.source,
    }
