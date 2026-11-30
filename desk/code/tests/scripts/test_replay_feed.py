"""Tests for scripts.replay_feed (Phase 9.F)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from scripts.replay_feed import feed, load_bars, rebase_to

_TEST_PORT = 28823
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"

_CSV = """open_time_utc,open,high,low,close,volume
2024-03-14T10:00:00+00:00,65000,65100,64900,65050,100
2024-03-14T11:00:00+00:00,65050,65200,65000,65150,120
2024-03-14T12:00:00+00:00,65150,65300,65100,65250,90
"""


def _write_csv(tmp_path: Path, text: str = _CSV) -> Path:
    p = tmp_path / "bars.csv"
    p.write_text(text, encoding="utf-8")
    return p


class TestLoadBars:
    def test_parses_rows(self, tmp_path: Path) -> None:
        bars = load_bars(_write_csv(tmp_path))
        assert len(bars) == 3
        assert bars[0]["open"] == 65000.0
        assert bars[0]["close"] == 65050.0
        assert bars[0]["source"] == "replay"
        assert bars[0]["open_time_utc"].startswith("2024-03-14T10:00:00")

    def test_limit(self, tmp_path: Path) -> None:
        bars = load_bars(_write_csv(tmp_path), limit=2)
        assert len(bars) == 2

    def test_naive_time_coerced_to_utc(self, tmp_path: Path) -> None:
        csv = "time,open,high,low,close,volume\n2024-03-14T10:00:00,1,2,0,1.5,10\n"
        bars = load_bars(_write_csv(tmp_path, csv))
        assert bars[0]["open_time_utc"].endswith("+00:00")

    def test_missing_time_column_raises(self, tmp_path: Path) -> None:
        csv = "o,h,l,c\n1,2,0,1\n"
        with pytest.raises(ValueError, match="time column"):
            load_bars(_write_csv(tmp_path, csv))


def _bars(closes: list[float]) -> list[dict]:
    return [
        {
            "open": c,
            "high": c + 1,
            "low": c - 1,
            "close": c,
            "volume": 1.0,
            "open_time_utc": f"2024-03-14T{i:02d}:00:00+00:00",
            "source": "replay",
        }
        for i, c in enumerate(closes)
    ]


class TestRebase:
    def test_known_values(self) -> None:
        # closes ramp 100..130; window=2 → detrend onto target 200.
        out = rebase_to(_bars([100, 110, 120, 130]), 200.0, window=2)
        assert [round(b["close"], 2) for b in out] == [200.0, 205.0, 205.0, 205.0]

    def test_shape_preserved(self) -> None:
        out = rebase_to(_bars([100, 110, 120, 130]), 200.0, window=2)
        for b in out:
            assert round(b["high"] - b["low"], 6) == 2.0  # additive shift keeps range
            assert round(b["close"] - b["open"], 6) == 0.0

    def test_trend_removed(self) -> None:
        raw = [100, 200, 300, 400, 500]
        out = rebase_to(_bars(raw), 1000.0, window=2)
        spread = max(b["close"] for b in out) - min(b["close"] for b in out)
        assert spread < (max(raw) - min(raw))  # slow trend flattened

    def test_empty(self) -> None:
        assert rebase_to([], 100.0) == []


@contextlib.asynccontextmanager
async def _server() -> AsyncIterator[BusServer]:
    s = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await s.start()
    try:
        yield s
    finally:
        await s.stop()


@pytest.mark.asyncio
async def test_feed_publishes_candles(tmp_path: Path) -> None:
    csv_path = _write_csv(tmp_path)
    async with _server():
        listener = BusClient(name="l", url=_TEST_URL)
        await listener.connect()
        got: list[MessageEnvelope] = []

        async def _on_candle(e: MessageEnvelope) -> None:
            got.append(e)

        await listener.subscribe("candles.BTCUSD.H1", _on_candle)
        await asyncio.sleep(0.1)

        n = await feed(
            csv_path=csv_path, instrument="BTCUSD", timeframe="H1", bus_url=_TEST_URL, delay_ms=10
        )
        assert n == 3
        # give the listener time to drain (publishes are fire-and-forget over ws)
        for _ in range(100):
            if len(got) >= 3:
                break
            await asyncio.sleep(0.02)
        assert len(got) == 3
        assert got[0].payload["symbol"] == "BTCUSD"
        assert got[0].payload["timeframe"] == "H1"
        assert got[0].payload["close"] == 65050.0
        await listener.close()
