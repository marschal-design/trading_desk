"""Real MT5 live bridge tests on ic_demo_1.

Marked local_only — opt-in via INTEGRATION_TEST_REAL_MT5=1.
Reads credentials from desk/state/dbs/credentials.db (DPAPI).
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from db.base import create_engine_for_db
from modules.candle_importer.models import Bar, HistoricalRange, Timeframe
from modules.candle_importer.sources.mt5_live import (
    MT5ConnectionConfig,
    MT5LiveBridge,
)
from modules.credential_manager.crisis_gate import CrisisGate
from modules.credential_manager.module import CredentialManager
from modules.terminal_manager.terminal_paths import terminal_exe_path

_REAL = os.environ.get("INTEGRATION_TEST_REAL_MT5") == "1"

pytestmark = pytest.mark.local_only

skip_if_no_mt5 = pytest.mark.skipif(not _REAL, reason="set INTEGRATION_TEST_REAL_MT5=1")

# Repo root: desk-platform/
REPO_ROOT = Path(__file__).resolve().parents[5]
STATE_DIR = REPO_ROOT / "desk" / "state"
CREDS_DB = STATE_DIR / "dbs" / "credentials.db"
LOCK_PATH = STATE_DIR / "crisis.lock"
IC_DEMO_1_EXE = Path(terminal_exe_path("ic_demo_1"))


def _load_ic_demo_1_config() -> MT5ConnectionConfig | None:
    """Read credentials for ic_demo_1; return None if not available."""
    if not CREDS_DB.exists() or not IC_DEMO_1_EXE.exists():
        return None
    engine = create_engine_for_db(CREDS_DB)
    gate = CrisisGate(lock_path=LOCK_PATH)
    if gate.is_locked():
        return None
    cm = CredentialManager(engine=engine, crisis_gate=gate)
    try:
        login = int(cm.get("ic_demo_1_mt5_login").decode("utf-8"))
        password = cm.get("ic_demo_1_mt5_password").decode("utf-8")
        server = cm.get("ic_demo_1_mt5_server").decode("utf-8")
    except KeyError:
        return None
    return MT5ConnectionConfig(
        account_id="ic_demo_1",
        exe_path=IC_DEMO_1_EXE,
        login=login,
        password=password,
        server=server,
        broker_id="ic_markets",
    )


@skip_if_no_mt5
def test_live_bridge_pull_recent_audusd_h1() -> None:
    """Connect to ic_demo_1 MT5, pull last 5 H1 bars of AUDUSD."""
    config = _load_ic_demo_1_config()
    if config is None:
        pytest.skip("ic_demo_1 credentials/exe not present")

    bridge = MT5LiveBridge(config=config)
    try:
        bridge.ensure_connected()
        bars = bridge.pull_recent(symbol="AUDUSD", timeframe=Timeframe.H1, n_bars=5)
        assert len(bars) == 5
        # Sanity: AUDUSD should be in 0.5-1.0 range
        for b in bars:
            assert 0.40 < b.open < 1.00, f"unexpected price: {b.open}"
            assert b.symbol == "AUDUSD"
            assert b.timeframe is Timeframe.H1
            assert b.source == "mt5"
        # Bars sorted ascending
        for i in range(1, len(bars)):
            assert bars[i].open_time_utc > bars[i - 1].open_time_utc
        print("\n  AUDUSD last 5 H1 bars (live):")
        for b in bars:
            print(f"    {b.open_time_utc} O={b.open:.5f} C={b.close:.5f}")
    finally:
        bridge.close()


@skip_if_no_mt5
def test_live_bridge_pull_historical_range() -> None:
    """Pull AUDUSD H1 for last 24h via copy_rates_range."""
    config = _load_ic_demo_1_config()
    if config is None:
        pytest.skip("ic_demo_1 credentials/exe not present")

    bridge = MT5LiveBridge(config=config)
    try:
        bridge.ensure_connected()
        end = datetime.now(tz=UTC)
        start = end - timedelta(days=1)
        bars = bridge.pull_historical(
            HistoricalRange(
                symbol="AUDUSD",
                timeframe=Timeframe.H1,
                start=start,
                end=end,
            )
        )
        # 24h could give up to 24 H1 bars (FX trades 24/5; weekends gap)
        assert 0 < len(bars) <= 25
        print(f"\n  AUDUSD last 24h H1 bars: {len(bars)}")
    finally:
        bridge.close()


@skip_if_no_mt5
def test_live_bridge_supports_symbol() -> None:
    """Verify the supports_symbol probe works for known + unknown."""
    config = _load_ic_demo_1_config()
    if config is None:
        pytest.skip("ic_demo_1 credentials/exe not present")

    bridge = MT5LiveBridge(config=config)
    try:
        # AUDUSD should exist on IC Markets demo
        assert bridge.supports_symbol("AUDUSD") is True
        # Garbage symbol should not
        assert bridge.supports_symbol("DEFINITELYNOTREAL_XYZ") is False
    finally:
        bridge.close()


@skip_if_no_mt5
@pytest.mark.asyncio
async def test_live_bridge_subscribe_emits_initial() -> None:
    """Subscribe to AUDUSD M1, wait briefly. We may or may not see a new
    bar in the test window depending on session, but the subscription
    should not crash and last_seen state should be initialized.
    """
    config = _load_ic_demo_1_config()
    if config is None:
        pytest.skip("ic_demo_1 credentials/exe not present")

    bridge = MT5LiveBridge(config=config, poll_interval_s=2.0)
    received: list[Bar] = []

    async def cb(b: Bar) -> None:
        received.append(b)

    try:
        bridge.ensure_connected()
        await bridge.subscribe_live(symbol="AUDUSD", timeframe=Timeframe.M1, callback=cb)
        # Short wait — we don't assert receipt because depends on market timing
        await asyncio.sleep(3.0)
        # last_seen should have been initialized
        assert ("AUDUSD", Timeframe.M1) in bridge._last_seen_bar_time
        print(f"\n  Subscribe initialized; received {len(received)} bars in 3s window")
    finally:
        await bridge.stop_polling()
        bridge.close()
