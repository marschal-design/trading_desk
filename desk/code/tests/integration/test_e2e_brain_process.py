"""End-to-end: boot the real brain as a process, talk to it, shut it down cleanly.

Everything else in the suite imports the platform into the test process. This test
does not: it launches `scripts.desk_run` exactly as a user does (env-driven config),
waits for the bus to answer, drives the cockpit's read path, then asks the brain to
stop over the bus and asserts the *process* exits 0.

That last part is the interesting one. `system.shutdown` is what `desk_ctl stop` and
the future cockpit shutdown button use, so a regression there means an operator is
left with a brain that ignores its off switch.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from bus.client import BusClient
from bus.rpc import CommandResult
from db.engines import make_prod_engines

CODE_ROOT = Path(__file__).resolve().parents[2]
BOOT_TIMEOUT_S = 120.0


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _tail(path: Path, lines: int = 40) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return "<no output>"


async def _connect(url: str, deadline: float) -> BusClient:
    """Poll until the brain answers, or fail with its own log so CI is debuggable."""
    last: Exception | None = None
    while time.monotonic() < deadline:
        client = BusClient(name="e2e", url=url)
        try:
            await client.connect()
            return client
        except Exception as exc:  # noqa: BLE001 — not up yet
            last = exc
            await asyncio.sleep(0.25)
    raise AssertionError(f"brain never answered on {url}: {last!r}")


# Winglets that must be up before this test starts asserting on behaviour. NOT the
# full set: `system.status` is answered by the runtime winglet, which is started
# early, and the reported list grows while the rest of the brain boots.
REQUIRED_WINGLETS = (
    "logging-module",
    "runtime-control",
    "strategy-orchestrator",
    "analytics-module",
)


async def _wait_for_ready(client: BusClient, deadline: float) -> dict[str, str]:
    """Poll `system.status` until the brain says its boot is complete.

    This is the contract a supervisor uses: an answer proves the bus is up, while
    `boot_complete` says every winglet of the composition has subscribed. The
    named winglets are asserted too, so a brain that claims readiness without them
    fails here rather than in a later query.
    """
    states: dict[str, str] = {}
    while time.monotonic() < deadline:
        res = await client.call("system.status", timeout_s=10.0)
        assert res.ok is True, res.raw
        states = {w["name"]: w["state"] for w in res.result.get("winglets", [])}
        ready = res.result.get("boot_complete") is True
        if ready and all(states.get(name) == "running" for name in REQUIRED_WINGLETS):
            return states
        await asyncio.sleep(0.1)
    raise AssertionError(
        f"brain never reported boot_complete with required winglets running: {states}"
    )


async def _wait_for_query(client: BusClient, topic: str, deadline: float) -> CommandResult:
    """Retry a request while its winglet has not subscribed yet.

    `no_subscriber` during boot means "not listening yet", not "broken": the
    analytics winglet subscribes after the runtime winglet answers status.
    """
    while True:
        res = await client.call(topic, timeout_s=10.0)
        if res.ok or res.code != "no_subscriber" or time.monotonic() >= deadline:
            return res
        await asyncio.sleep(0.1)


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_the_brain_boots_answers_and_shuts_down_on_request(tmp_path: Path) -> None:
    db_root = tmp_path / "dbs"
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    port = _free_port()
    url = f"ws://127.0.0.1:{port}"
    out_path = tmp_path / "brain.log"

    env = os.environ.copy()
    env.update(
        {
            "DESK_DB_ROOT": str(db_root),
            "DESK_STATE_DIR": str(state_dir),
            "DESK_BUS_PORT": str(port),
            "DESK_LOG_DIR": str(tmp_path / "logs"),
            "DESK_CRISIS_LOCK_PATH": str(tmp_path / "crisis.lock"),
            # Keep the boot offline: no MT5, no Telegram.
            "DESK_TELEGRAM_TOKEN": "",
            "DESK_TELEGRAM_ADMIN_ID": "",
            "DESK_MT5_BROKER": "",
            "DESK_MT5_EXE": "",
            "PYTHONUNBUFFERED": "1",
        }
    )
    with out_path.open("w", encoding="utf-8") as out:
        proc = subprocess.Popen(  # noqa: S603 — fixed argv, no shell
            [sys.executable, "-m", "scripts.desk_run"],
            cwd=str(CODE_ROOT),
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    client: BusClient | None = None
    try:
        client = await _connect(url, deadline=time.monotonic() + BOOT_TIMEOUT_S)
        status = await client.call("system.status", timeout_s=10.0)
        assert status.ok is True, status.raw
        # The reported root is the one we asked for — not whatever the machine had.
        assert Path(status.result["db_root"]).resolve() == db_root.resolve()
        assert status.result["pid"] > 0
        assert status.result["winglets"], "brain reported no winglets"
        # Readiness is an explicit contract now: the brain says when its own
        # composition is finished, and waiting for that is what a supervisor does.
        states = await _wait_for_ready(client, deadline=time.monotonic() + 60.0)
        assert status.result.get("boot_complete") in (True, False)  # field always present
        broken = {name: state for name, state in states.items() if state in ("error", "crashed")}
        assert not broken, f"winglets failed to start: {broken}"

        strategies = await _wait_for_query(
            client,
            "analytics.request.strategies_list",
            deadline=time.monotonic() + 30.0,
        )
        assert strategies.ok is True, strategies.raw
        assert strategies.result, "cockpit would show an empty strategy list"

        # The cockpit's off switch: accepted over the bus, then the process exits.
        shutdown = await client.call("system.shutdown", timeout_s=10.0)
        assert shutdown.ok is True, shutdown.raw
        assert shutdown.result["stopping"] is True

        assert proc.wait(timeout=60) == 0, _tail(out_path)
        log = out_path.read_text(encoding="utf-8", errors="replace")
        assert "READY" in log
        assert "system.shutdown received" in log
    finally:
        if client is not None:
            await client.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)

    # The brain wrote its DBs under the temp root, so the stop was a clean stop
    # (no half-migrated schema left behind).
    engines = make_prod_engines(db_root)
    engines.dispose_all()
