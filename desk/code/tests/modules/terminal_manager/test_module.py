"""Tests for TerminalManager module — using a fake "MT5" subprocess.

Real MT5 spawn tests are in test_real_mt5_spawn.py (local_only marker).
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import psutil
import pytest

from modules.terminal_manager.module import TerminalManager
from modules.terminal_manager.restart_policy import RestartPolicy
from modules.terminal_manager.spawner import SpawnError, TerminalConfig

# Use a tiny Python "fake MT5" that just sleeps — lets us test process
# lifecycle without actually launching a real broker terminal.
FAKE_MT5_SCRIPT = """
import sys, time
sleep_s = float(sys.argv[1]) if len(sys.argv) > 1 else 30.0
time.sleep(sleep_s)
"""

# Fake spawn doesn't fork (no MT5 self-fork) so use a short fork-wait
FAKE_FORK_WAIT_S = 0.3


@pytest.fixture
def fake_mt5_exe(tmp_path: Path) -> Path:
    """Create a 'terminal64.bat' that runs a Python script for N seconds."""
    script = tmp_path / "fake_mt5_script.py"
    script.write_text(FAKE_MT5_SCRIPT)

    if sys.platform == "win32":
        bat = tmp_path / "terminal64.bat"
        bat.write_text(f'@echo off\n"{sys.executable}" "{script}" 30\n')
        return bat
    else:
        wrapper = tmp_path / "terminal64.exe"
        wrapper.write_text(f'#!/bin/sh\n"{sys.executable}" "{script}" 30\n')
        wrapper.chmod(0o755)
        return wrapper


# ---------- Pure spawn behavior ----------


class TestSpawnError:
    def test_missing_exe_raises(self, tmp_path: Path) -> None:
        from modules.terminal_manager.spawner import spawn_mt5

        cfg = TerminalConfig(account_id="x", exe_path=tmp_path / "nonexistent.exe")
        with pytest.raises(SpawnError):
            spawn_mt5(cfg, fork_wait_s=0.1)


# ---------- TerminalManager basic lifecycle ----------


class TestTerminalManagerLifecycle:
    @pytest.mark.asyncio
    async def test_spawn_and_status(self, fake_mt5_exe: Path) -> None:
        cfg = TerminalConfig(account_id="fake_1", exe_path=fake_mt5_exe)
        mgr = TerminalManager([cfg], monitor_interval_s=10.0, fork_wait_s=FAKE_FORK_WAIT_S)
        try:
            await mgr.spawn("fake_1")
            await asyncio.sleep(0.5)
            status = mgr.status()
            assert status["fake_1"]["alive"] is True
            assert status["fake_1"]["pid"] is not None
        finally:
            await mgr.stop_all()

    @pytest.mark.asyncio
    async def test_stop_terminates_process(self, fake_mt5_exe: Path) -> None:
        cfg = TerminalConfig(account_id="fake_1", exe_path=fake_mt5_exe)
        mgr = TerminalManager([cfg], fork_wait_s=FAKE_FORK_WAIT_S)
        await mgr.spawn("fake_1")
        await asyncio.sleep(0.5)
        pid = mgr.terminals["fake_1"].pid
        assert pid is not None
        await mgr.stop_all()
        await asyncio.sleep(0.5)
        # PID should be gone
        try:
            p = psutil.Process(pid)
            assert p.status() in (psutil.STATUS_DEAD, psutil.STATUS_ZOMBIE)
        except psutil.NoSuchProcess:
            pass  # expected — process is gone

    @pytest.mark.asyncio
    async def test_unknown_account_id_raises(self) -> None:
        mgr = TerminalManager([])
        with pytest.raises(KeyError):
            await mgr.spawn("nonexistent")


class TestCrisisKick:
    @pytest.mark.asyncio
    async def test_kick_terminates_and_marks_paused(self, fake_mt5_exe: Path) -> None:
        cfg = TerminalConfig(account_id="fake_1", exe_path=fake_mt5_exe)
        mgr = TerminalManager([cfg], fork_wait_s=FAKE_FORK_WAIT_S)
        try:
            await mgr.spawn("fake_1")
            await asyncio.sleep(0.5)
            assert mgr.terminals["fake_1"].is_alive

            await mgr.kick_credentials()
            await asyncio.sleep(0.5)
            assert mgr.terminals["fake_1"].crisis_paused is True
            assert mgr.terminals["fake_1"].handle is None
        finally:
            await mgr.stop_all()

    @pytest.mark.asyncio
    async def test_resume_clears_pause_and_respawns(self, fake_mt5_exe: Path) -> None:
        cfg = TerminalConfig(account_id="fake_1", exe_path=fake_mt5_exe)
        mgr = TerminalManager([cfg], fork_wait_s=FAKE_FORK_WAIT_S)
        try:
            await mgr.spawn("fake_1")
            await asyncio.sleep(0.5)
            await mgr.kick_credentials()
            await asyncio.sleep(0.3)

            await mgr.resume("fake_1")
            await asyncio.sleep(0.5)
            assert mgr.terminals["fake_1"].crisis_paused is False
            assert mgr.terminals["fake_1"].is_alive
        finally:
            await mgr.stop_all()


class TestMonitorLoopRestart:
    @pytest.mark.asyncio
    async def test_crashed_process_respawns(self, fake_mt5_exe: Path) -> None:
        """Kill the spawned process — monitor loop should detect + respawn."""
        cfg = TerminalConfig(account_id="fake_1", exe_path=fake_mt5_exe)
        mgr = TerminalManager(
            [cfg],
            restart_policy=RestartPolicy(retry_delay_s=0.2),
            monitor_interval_s=0.3,
            fork_wait_s=FAKE_FORK_WAIT_S,
        )
        try:
            await mgr.start_all()
            await asyncio.sleep(0.5)
            initial_pid = mgr.terminals["fake_1"].pid
            assert initial_pid is not None

            # Kill via psutil (since fake exe doesn't fork, popen.pid == handle.pid)
            psutil.Process(initial_pid).kill()

            # Wait for monitor to notice + respawn
            for _ in range(50):  # up to 5s (incl fork-wait)
                await asyncio.sleep(0.1)
                new_pid = mgr.terminals["fake_1"].pid
                if new_pid is not None and new_pid != initial_pid:
                    break

            assert mgr.terminals["fake_1"].pid != initial_pid
            assert mgr.terminals["fake_1"].is_alive
        finally:
            await mgr.stop_all()

    @pytest.mark.asyncio
    async def test_giving_up_after_retry_budget(self, fake_mt5_exe: Path) -> None:
        """If process keeps crashing fast, terminal-manager gives up + alerts."""
        bad_script = fake_mt5_exe.parent / "bad_script.py"
        bad_script.write_text("import sys; sys.exit(1)\n")
        bad_bat = fake_mt5_exe.parent / "bad_terminal64.bat"
        bad_bat.write_text(f'@echo off\n"{sys.executable}" "{bad_script}"\n')

        cfg = TerminalConfig(account_id="bad_1", exe_path=bad_bat)
        mgr = TerminalManager(
            [cfg],
            restart_policy=RestartPolicy(max_retries=2, retry_delay_s=0.1),
            monitor_interval_s=0.3,
            fork_wait_s=FAKE_FORK_WAIT_S,
        )
        gave_up: list[str] = []

        async def on_giving_up(account_id: str) -> None:
            gave_up.append(account_id)

        mgr.on_giving_up = on_giving_up

        try:
            await mgr.start_all()
            for _ in range(80):  # up to 8s
                await asyncio.sleep(0.1)
                if "bad_1" in gave_up:
                    break

            assert "bad_1" in gave_up
            assert mgr.terminals["bad_1"].tracker.consecutive_crashes > 2
        finally:
            await mgr.stop_all()
