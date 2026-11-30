"""ExecutionSupervisor tests (Phase 9.E step 5) — CI via FakeExecutionLauncher.

Proves the per-account process lifecycle + restart-budget logic without real OS
processes: spawn-all, crash → auto-restart within budget, budget exhaustion →
give-up, operator stop = no auto-restart, per-account isolation.
"""

from __future__ import annotations

import asyncio

import pytest

from modules.broker_bridge import ExecutionSupervisor, FakeExecutionLauncher
from modules.terminal_manager.restart_policy import RestartPolicy


def _sup(account_ids, launcher, **kw) -> ExecutionSupervisor:
    # fast monitor + zero restart delay so tests don't sleep
    policy = kw.pop("policy", RestartPolicy(max_retries=3, retry_delay_s=0.0))
    return ExecutionSupervisor(
        account_ids, launcher, restart_policy=policy, monitor_interval_s=0.05, **kw
    )


async def _wait(predicate, timeout: float = 2.0, interval: float = 0.02) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"predicate not true within {timeout}s")


@pytest.mark.asyncio
async def test_start_all_spawns_each_account() -> None:
    launcher = FakeExecutionLauncher()
    sup = _sup(["ic_demo_5", "ic_demo_6"], launcher)
    await sup.start_all()
    try:
        assert sorted(launcher.launched) == ["ic_demo_5", "ic_demo_6"]
        assert sup.status()["ic_demo_5"]["alive"] is True
        assert sup.status()["ic_demo_6"]["alive"] is True
    finally:
        await sup.stop_all()


@pytest.mark.asyncio
async def test_crash_triggers_restart() -> None:
    launcher = FakeExecutionLauncher()
    sup = _sup(["ic_demo_5"], launcher)
    await sup.start_all()
    try:
        # simulate the process dying
        launcher.handles["ic_demo_5"].kill_for_test()
        # monitor should detect + relaunch → a second launch recorded
        await _wait(lambda: launcher.launched.count("ic_demo_5") >= 2)
        assert sup.status()["ic_demo_5"]["alive"] is True
        assert sup.status()["ic_demo_5"]["consecutive_crashes"] >= 1
    finally:
        await sup.stop_all()


@pytest.mark.asyncio
async def test_isolation_one_crash_does_not_touch_other() -> None:
    launcher = FakeExecutionLauncher()
    sup = _sup(["ic_demo_5", "ic_demo_6"], launcher)
    await sup.start_all()
    try:
        handle6_before = launcher.handles["ic_demo_6"]
        launcher.handles["ic_demo_5"].kill_for_test()
        await _wait(lambda: launcher.launched.count("ic_demo_5") >= 2)
        # demo_6's handle is untouched (same object, still alive)
        assert launcher.handles["ic_demo_6"] is handle6_before
        assert launcher.launched.count("ic_demo_6") == 1
    finally:
        await sup.stop_all()


@pytest.mark.asyncio
async def test_budget_exhaustion_gives_up() -> None:
    launcher = FakeExecutionLauncher()
    gave_up: list[str] = []

    async def _on_giving_up(account_id: str) -> None:
        gave_up.append(account_id)

    sup = _sup(["ic_demo_5"], launcher, policy=RestartPolicy(max_retries=2, retry_delay_s=0.0))
    sup.on_giving_up = _on_giving_up
    await sup.start_all()
    try:
        # kill repeatedly; after max_retries+1 crashes the supervisor gives up
        for _ in range(5):
            h = launcher.handles.get("ic_demo_5")
            if h is not None and h.is_alive():
                h.kill_for_test()
            await asyncio.sleep(0.06)
        await _wait(lambda: sup.status()["ic_demo_5"]["stopped"] is True, timeout=2.0)
        assert gave_up == ["ic_demo_5"]
    finally:
        await sup.stop_all()


@pytest.mark.asyncio
async def test_stop_all_terminates_and_no_restart() -> None:
    launcher = FakeExecutionLauncher()
    sup = _sup(["ic_demo_5"], launcher)
    await sup.start_all()
    handle = launcher.handles["ic_demo_5"]
    await sup.stop_all()
    assert handle.terminated is True
    # after stop, even a "death" must not relaunch
    before = launcher.launched.count("ic_demo_5")
    await asyncio.sleep(0.15)
    assert launcher.launched.count("ic_demo_5") == before


@pytest.mark.asyncio
async def test_launch_failure_is_handled() -> None:
    launcher = FakeExecutionLauncher(fail_accounts={"ic_demo_5"})
    sup = _sup(["ic_demo_5"], launcher)
    # spawn raises inside start_all → should not crash the supervisor construction;
    # start_all propagates? We guard: spawn() failure on initial start surfaces.
    with pytest.raises(Exception):  # noqa: B017 - ExecutionLaunchError
        await sup.start_all()
    await sup.stop_all()
