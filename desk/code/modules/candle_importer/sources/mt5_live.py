"""MT5LiveBridge — live + recent candle source via MetaTrader5 Python pkg.

Architecture note (per Stijn 2026-05-09):
  candle-importer holds 1 MT5 connection per BROKER TYPE (not per
  account), because candle data is symbol-scoped not account-scoped.
  For execution/account state (Phase 4+), per-account connections live
  in strategy winglets. This module is read-only for candles.

The MetaTrader5 Python package has GLOBAL process state — only ONE
active MT5 connection per process. So candle-importer winglet must run
its own process per broker type. For multi-broker future (IC + FTMO +
Pepperstone), spawn multiple candle-importer winglets.

Connection lifecycle:
  - ensure_connected() lazy-initializes the connection on first call
  - reconnects automatically if mt5.terminal_info() returns None
  - close() called on winglet shutdown
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from errors.taxonomy import PersistentError, SafetyCriticalError

from ..models import Bar, HistoricalRange, Timeframe
from .base import CandleSource

_log = logging.getLogger(__name__)


# Map our Timeframe → MT5 TIMEFRAME_* enum
def _mt5_timeframe(tf: Timeframe):
    """Lazy import + map (avoids requiring MetaTrader5 at module-load time)."""
    import MetaTrader5 as mt5

    return {
        Timeframe.M1: mt5.TIMEFRAME_M1,
        Timeframe.M5: mt5.TIMEFRAME_M5,
        Timeframe.M15: mt5.TIMEFRAME_M15,
        Timeframe.M30: mt5.TIMEFRAME_M30,
        Timeframe.H1: mt5.TIMEFRAME_H1,
        Timeframe.H4: mt5.TIMEFRAME_H4,
        Timeframe.D1: mt5.TIMEFRAME_D1,
    }[tf]


@dataclass(frozen=True)
class MT5ConnectionConfig:
    """Connection params for ONE MT5 broker session."""

    account_id: str  # for logging, e.g. "ic_demo_1"
    exe_path: Path
    login: int
    password: str
    server: str
    broker_id: str  # e.g. "ic_markets" — used for SymbolCatalog mapping


class MT5ConnectionError(PersistentError):
    """MT5 initialize/login failed."""


class MT5SymbolNotFoundError(SafetyCriticalError):
    """Requested symbol not in broker catalog. Bug or misconfiguration."""


class MT5LiveBridge(CandleSource):
    """Live + recent candles from a logged-in MT5 broker connection.

    Subscribers get pushed Bar objects on each new bar close. Polling
    interval defaults to 5s — well below 1m granularity so we never miss
    a bar close (FX trades 24/5, crypto 24/7).
    """

    name = "mt5"

    def __init__(
        self,
        *,
        config: MT5ConnectionConfig,
        poll_interval_s: float = 5.0,
        symbol_resolver: Callable[[str], str] | None = None,
    ) -> None:
        """`symbol_resolver`: optional callable canonical → broker name.
        Defaults to identity (canonical = broker name).
        """
        self.config = config
        self.poll_interval_s = poll_interval_s
        self._symbol_resolver = symbol_resolver or (lambda c: c)
        self._connected = False
        self._subscriptions: dict[
            tuple[str, Timeframe], list[Callable[[Bar], Awaitable[None]]]
        ] = {}
        self._last_seen_bar_time: dict[tuple[str, Timeframe], datetime] = {}
        self._poll_task: asyncio.Task | None = None  # type: ignore[type-arg]
        self._stop_event = asyncio.Event()
        # Broker names already symbol_select-ed this session. A symbol that is
        # not in Market Watch (visible=False, e.g. ETHUSD on a fresh terminal)
        # returns no rates from copy_rates until selected — so we select once.
        self._selected_symbols: set[str] = set()

    # ---------- Connection management ----------

    def ensure_connected(self) -> None:
        """Idempotent: connect if not already connected (or reconnect if dead)."""
        try:
            import MetaTrader5 as mt5
        except ImportError as e:
            raise MT5ConnectionError("MetaTrader5 package not installed", cause=e) from e

        if self._connected:
            # Verify still alive
            info = mt5.terminal_info()
            if info is not None:
                return
            _log.warning("MT5 connection dead, reconnecting")
            with contextlib.suppress(Exception):
                mt5.shutdown()
            self._connected = False

        ok = mt5.initialize(
            path=str(self.config.exe_path),
            login=self.config.login,
            password=self.config.password,
            server=self.config.server,
            portable=True,
            timeout=30000,
        )
        if not ok:
            err = mt5.last_error()
            raise MT5ConnectionError(
                f"MT5 initialize/login failed: {err}",
                context={
                    "account_id": self.config.account_id,
                    "server": self.config.server,
                    "mt5_error": str(err),
                },
            )
        self._connected = True
        _log.info(
            "MT5LiveBridge connected: account=%s server=%s",
            self.config.account_id,
            self.config.server,
        )

    def close(self) -> None:
        try:
            import MetaTrader5 as mt5

            mt5.shutdown()
        except Exception:  # noqa: BLE001
            pass
        self._connected = False

    def _ensure_symbol_selected(self, mt5, broker_name: str) -> None:  # noqa: ANN001
        """symbol_select a broker name once (no-op if already done). A symbol
        with visible=False ticks no rates until added to Market Watch."""
        if broker_name in self._selected_symbols:
            return
        with contextlib.suppress(Exception):
            mt5.symbol_select(broker_name, True)
        self._selected_symbols.add(broker_name)

    def supports_symbol(self, canonical: str) -> bool:
        try:
            self.ensure_connected()
            import MetaTrader5 as mt5

            broker_name = self._symbol_resolver(canonical)
            info = mt5.symbol_info(broker_name)
            return info is not None
        except Exception:  # noqa: BLE001
            return False

    # ---------- CandleSource interface ----------

    def pull_historical(self, range_: HistoricalRange) -> list[Bar]:
        """Pull a date range. MT5 has limited history (~12-24 months for
        demo accounts), so caller should fall back to archive sources for
        deep historical pulls.
        """
        self.ensure_connected()
        import MetaTrader5 as mt5

        broker_name = self._symbol_resolver(range_.symbol)
        self._ensure_symbol_selected(mt5, broker_name)
        rates = mt5.copy_rates_range(
            broker_name, _mt5_timeframe(range_.timeframe), range_.start, range_.end
        )
        if rates is None:
            err = mt5.last_error()
            _log.warning("MT5 copy_rates_range returned None for %s: %s", broker_name, err)
            return []
        return self._rates_to_bars(rates, range_.symbol, range_.timeframe)

    def pull_recent(self, *, symbol: str, timeframe: Timeframe, n_bars: int) -> list[Bar]:
        """Pull the last N bars (live broker data). Used for 'what's the
        current state?' queries — distinguish from archive pulls.
        """
        self.ensure_connected()
        import MetaTrader5 as mt5

        broker_name = self._symbol_resolver(symbol)
        self._ensure_symbol_selected(mt5, broker_name)
        rates = mt5.copy_rates_from_pos(broker_name, _mt5_timeframe(timeframe), 0, n_bars)
        if rates is None:
            err = mt5.last_error()
            raise MT5SymbolNotFoundError(
                f"MT5 returned no data for {broker_name}: {err}",
                context={"canonical": symbol, "broker_name": broker_name},
            )
        return self._rates_to_bars(rates, symbol, timeframe)

    # ---------- Live subscription ----------

    async def subscribe_live(
        self,
        *,
        symbol: str,
        timeframe: Timeframe,
        callback: Callable[[Bar], Awaitable[None]],
    ) -> None:
        """Register a callback for new bar closes. Idempotent — multiple
        subscribers per (symbol, tf) all get notified.
        """
        key = (symbol, timeframe)
        self._subscriptions.setdefault(key, []).append(callback)
        # Initialize last-seen so we don't fire immediately on stale bar
        if key not in self._last_seen_bar_time:
            try:
                self.ensure_connected()
                last_bars = self.pull_recent(symbol=symbol, timeframe=timeframe, n_bars=1)
                if last_bars:
                    self._last_seen_bar_time[key] = last_bars[-1].open_time_utc
            except Exception as e:  # noqa: BLE001
                _log.warning("Initial pull for %s %s failed: %s", symbol, timeframe, e)

        # Start poll task if not running
        if self._poll_task is None:
            self._poll_task = asyncio.create_task(
                self._poll_loop(), name=f"mt5-live-poll-{self.config.account_id}"
            )

    async def stop_polling(self) -> None:
        """Stop the live polling loop. Subscribers persist for next start."""
        self._stop_event.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._poll_task
            self._poll_task = None
        self._stop_event.clear()

    # ---------- Internals ----------

    async def _poll_loop(self) -> None:
        """For each subscribed (symbol, tf), pull last 2 bars; if a new
        completed bar appeared, emit to callbacks.
        """
        try:
            while not self._stop_event.is_set():
                for (symbol, timeframe), callbacks in list(self._subscriptions.items()):
                    try:
                        # Pull last 2 bars; the most recent is current (in-progress),
                        # the second-to-last is the latest CLOSED bar.
                        bars = await asyncio.to_thread(
                            self.pull_recent,
                            symbol=symbol,
                            timeframe=timeframe,
                            n_bars=2,
                        )
                        if len(bars) < 2:
                            continue
                        latest_closed = bars[-2]
                        last_seen = self._last_seen_bar_time.get((symbol, timeframe))
                        if last_seen is None or latest_closed.open_time_utc > last_seen:
                            self._last_seen_bar_time[(symbol, timeframe)] = (
                                latest_closed.open_time_utc
                            )
                            # Emit to all callbacks
                            for cb in callbacks:
                                try:
                                    await cb(latest_closed)
                                except Exception as e:  # noqa: BLE001
                                    _log.warning("Subscriber callback raised: %s", e)
                    except Exception as e:  # noqa: BLE001
                        _log.warning("Poll cycle error for %s %s: %s", symbol, timeframe, e)

                # Sleep until next poll or stop signal
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval_s)
        except asyncio.CancelledError:
            raise

    def _rates_to_bars(self, rates, canonical_symbol: str, tf: Timeframe) -> list[Bar]:
        """Convert MT5 rates ndarray → list[Bar]. UTC-aware timestamps."""
        bars: list[Bar] = []
        for r in rates:
            # MT5 'time' is Unix epoch seconds (UTC)
            ts = datetime.fromtimestamp(int(r["time"]), tz=UTC)
            bars.append(
                Bar(
                    symbol=canonical_symbol,
                    timeframe=tf,
                    open_time_utc=ts,
                    open=float(r["open"]),
                    high=float(r["high"]),
                    low=float(r["low"]),
                    close=float(r["close"]),
                    volume=float(r["tick_volume"]),
                    source=self.name,
                )
            )
        return bars
