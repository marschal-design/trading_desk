"""Real MT5 spawn tests on ic_demo_1 (per Stijn's decision).

Marked local_only — opt-in via INTEGRATION_TEST_REAL_MT5=1.

These tests actually launch a real MT5 portable terminal. Each test
takes 5-15s due to MT5 startup. Run sparingly.

NOTE: terminal-manager only checks PID — doesn't login or talk to
broker. So these tests verify process spawn + crash detection only.
For broker-login validation, see scripts/discover_symbols.py.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from modules.terminal_manager.module import TerminalManager
from modules.terminal_manager.restart_policy import RestartPolicy
from modules.terminal_manager.spawner import TerminalConfig
from modules.terminal_manager.terminal_paths import terminal_exe_path

_REAL_MT5 = os.environ.get("INTEGRATION_TEST_REAL_MT5") == "1"

pytestmark = pytest.mark.local_only

skip_if_no_mt5 = pytest.mark.skipif(
    not _REAL_MT5,
    reason="set INTEGRATION_TEST_REAL_MT5=1 + ensure ic_demo_1 MT5 install exists",
)

IC_DEMO_1_PATH = Path(terminal_exe_path("ic_demo_1"))


@skip_if_no_mt5
@pytest.mark.asyncio
async def test_real_mt5_spawn_and_kill_ic_demo_1() -> None:
    """Real MT5: spawn ic_demo_1, verify process alive, then terminate."""
    if not IC_DEMO_1_PATH.exists():
        pytest.skip(f"MT5 not installed at {IC_DEMO_1_PATH}")

    cfg = TerminalConfig(account_id="ic_demo_1", exe_path=IC_DEMO_1_PATH)
    mgr = TerminalManager([cfg], monitor_interval_s=10.0)
    try:
        await mgr.spawn("ic_demo_1")
        # MT5 takes a moment to fully start
        await asyncio.sleep(2.0)
        status = mgr.status()
        assert status["ic_demo_1"]["alive"] is True
        assert status["ic_demo_1"]["pid"] is not None
        print(f"  Spawned MT5 PID={status['ic_demo_1']['pid']}")
    finally:
        await mgr.stop_all()


@skip_if_no_mt5
@pytest.mark.asyncio
async def test_real_mt5_monitor_detects_kill() -> None:
    """Real MT5: spawn, kill the process externally, monitor detects + respawns."""
    if not IC_DEMO_1_PATH.exists():
        pytest.skip(f"MT5 not installed at {IC_DEMO_1_PATH}")

    cfg = TerminalConfig(account_id="ic_demo_1", exe_path=IC_DEMO_1_PATH)
    mgr = TerminalManager(
        [cfg],
        restart_policy=RestartPolicy(retry_delay_s=1.0, max_retries=2),
        monitor_interval_s=1.0,
    )
    try:
        await mgr.start_all()
        # Let MT5 fully start (takes ~5-10s typically)
        await asyncio.sleep(5.0)
        initial_pid = mgr.terminals["ic_demo_1"].pid
        assert initial_pid is not None

        # Kill via psutil — simulates external crash
        import psutil

        psutil.Process(initial_pid).kill()
        print(f"  Killed initial PID={initial_pid}")

        # Wait for monitor to detect + respawn (max 30s for MT5 cold start
        # incl. fork-discovery wait)
        respawned = False
        for _ in range(60):
            await asyncio.sleep(0.5)
            new_pid = mgr.terminals["ic_demo_1"].pid
            if new_pid is not None and new_pid != initial_pid:
                respawned = True
                print(f"  Respawned PID={new_pid}")
                break
        assert respawned, "MT5 did not respawn within timeout"
    finally:
        await mgr.stop_all()


@skip_if_no_mt5
@pytest.mark.asyncio
async def test_real_mt5_crisis_kick() -> None:
    """Real MT5: spawn, then crisis-kick — process terminated + paused."""
    if not IC_DEMO_1_PATH.exists():
        pytest.skip(f"MT5 not installed at {IC_DEMO_1_PATH}")

    cfg = TerminalConfig(account_id="ic_demo_1", exe_path=IC_DEMO_1_PATH)
    mgr = TerminalManager([cfg], monitor_interval_s=10.0)
    try:
        await mgr.spawn("ic_demo_1")
        await asyncio.sleep(2.0)
        assert mgr.terminals["ic_demo_1"].is_alive

        await mgr.kick_credentials()
        await asyncio.sleep(2.0)

        assert mgr.terminals["ic_demo_1"].crisis_paused is True
        assert mgr.terminals["ic_demo_1"].handle is None
        print("  Crisis kick: process terminated, marked paused")
    finally:
        await mgr.stop_all()
