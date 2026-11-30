"""StrategyGroupingWinglet — runs the 2 detection rules on a schedule.

Per BUS_TOPICS.md:
  - SUBSCRIBES `strategy_grouping.run_now` → trigger immediate check
  - PUBLISHES `analytics.audit_findings.created` after writing each finding
    (one event per finding for downstream subscribers)

Cron cadence default 1h. Each tick:
  - run_all_checks() — writes findings via FindingsStore
  - publish notification of each new finding for live UI / claude-cli-admin
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime

from sqlalchemy.engine import Engine

from bus.message import MessageEnvelope
from modules.analytics import FindingsStore
from winglets.base import BaseWinglet

from .detector import StrategyGroupingChecker

_log = logging.getLogger(__name__)

DEFAULT_INTERVAL_S = 60 * 60  # 1 hour


class StrategyGroupingWinglet(BaseWinglet):
    name = "strategy-grouping"

    def __init__(
        self,
        *,
        platform_engine: Engine,
        analytics_engine: Engine,
        bus_url: str = "ws://127.0.0.1:7777",
        interval_s: float = DEFAULT_INTERVAL_S,
        same_instrument_threshold: int = 3,
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.analytics_engine = analytics_engine
        self.findings_store = FindingsStore(analytics_engine)
        self.checker = StrategyGroupingChecker(
            platform_engine=platform_engine,
            findings_store=self.findings_store,
            same_instrument_threshold=same_instrument_threshold,
        )
        self.interval_s = interval_s
        self._stop_event = asyncio.Event()
        self._loop_task: asyncio.Task | None = None

    async def on_start(self) -> None:
        await self.subscribe("strategy_grouping.run_now")
        self._stop_event.clear()
        self._loop_task = asyncio.create_task(self._scheduler_loop())

    async def on_stop(self) -> None:
        self._stop_event.set()
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._loop_task
            self._loop_task = None

    async def on_message(self, envelope: MessageEnvelope) -> None:
        if envelope.topic == "strategy_grouping.run_now":
            await self._run_once()

    async def _scheduler_loop(self) -> None:
        # Initial run on start, then on interval
        await self._run_once()
        try:
            while not self._stop_event.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval_s)
                if self._stop_event.is_set():
                    break
                await self._run_once()
        except asyncio.CancelledError:
            raise

    async def _run_once(self) -> None:
        # Run checks off the event loop (sync DB work)
        try:
            results = await asyncio.to_thread(self.checker.run_all_checks)
        except Exception as e:  # noqa: BLE001
            _log.warning("strategy-grouping run_all_checks failed: %s", e)
            return
        total = sum(len(v) for v in results.values())
        if total == 0:
            return
        await self.publish(
            "analytics.audit_findings.created",
            {
                "source_module": "strategy-grouping",
                "ts_utc": datetime.now(tz=UTC).isoformat(),
                "summary": {k: len(v) for k, v in results.items()},
            },
        )
