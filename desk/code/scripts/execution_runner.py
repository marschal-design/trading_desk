"""execution_runner — entry point for ONE per-account execution process (Phase 9.E step 5).

Launched by SubprocessExecutionLauncher as:
    python -m scripts.execution_runner --account <id> --bus-url ws://127.0.0.1:7777

Boots a single BrokerBridgeWinglet for `--account`, connecting to the shared bus. One
such process per account × terminal — this is where MT5's one-init-per-process rule is
honoured (the BrokerClient's MT5 connection lives here, isolated from other accounts and
from the brain). A hang/timeout in this process is contained: the brain's
ExecutionSupervisor restarts only this one.

The BrokerClient is built by `_make_broker_client`:
  - default: Mt5BrokerClient (real MetaTrader5 SDK — fully implemented + live-proven on
    ic_demo_5, 2026-06-03). Attaches to the account's already-running, logged-in terminal.
  - --mock: MockBrokerClient (for the supervised harness / smoke tests before MT5)

NOT for paper accounts — those run in-process in the brain (PaperTraderWinglet). The
brain only launches an execution process for demo/live accounts.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
sys.path.insert(0, str(_CODE_ROOT))
sys.path.insert(0, str(_CODE_ROOT.parent))

# ruff: noqa: E402
from modules.broker_bridge import (
    BrokerAccountStateWinglet,
    BrokerBridgeWinglet,
    MockBrokerClient,
)
from modules.broker_bridge.broker_client import BrokerClient

_log = logging.getLogger("execution_runner")


def _load_cost_model():  # noqa: ANN202 — optional CostModel
    """Load `desk/paper/default_costs.json`; None if it is missing/unreadable.

    A missing file degrades to the legacy point convention (with a warning), so a
    botched deploy cannot stop execution — but the normal path is real USD.
    """
    try:
        from modules.paper_trader import load_default_costs

        return load_default_costs(_CODE_ROOT.parent / "paper" / "default_costs.json")
    except Exception as e:  # noqa: BLE001 — never block execution on cost metadata
        _log.warning("cost model unavailable (%s) — risk figures fall back to points", e)
        return None


def _make_broker_client(account_id: str, *, use_mock: bool) -> BrokerClient:
    if use_mock:
        return MockBrokerClient(account_id=account_id)
    # Real MT5 client (fully implemented). It attaches to THIS account's already-running,
    # logged-in terminal via its exe path (essential once >1 terminal runs — a path-less
    # initialize() attaches to an ambiguous/default terminal). The terminal must already
    # be up + AutoTrading on (scripts.enable_autotrading). Explicit login params are a
    # future enhancement for unattended boot.
    from modules.broker_bridge import Mt5BrokerClient  # pragma: no cover
    from modules.terminal_manager.terminal_paths import exe_for  # pragma: no cover

    return Mt5BrokerClient(account_id=account_id, exe_path=exe_for(account_id))  # pragma: no cover


async def _main(account_id: str, bus_url: str, *, use_mock: bool, gate_secret: str | None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)-24s %(levelname)-7s %(message)s",
    )
    broker = _make_broker_client(account_id, use_mock=use_mock)
    # Same cost model the paper side uses: without it demo/live risk, R-multiples
    # and the open-risk budget were computed in price points (audit H2).
    cost_model = _load_cost_model()
    wg = BrokerBridgeWinglet(
        account_id=account_id,
        broker=broker,
        bus_url=bus_url,
        cost_model=cost_model,
        gate_secret=gate_secret,
    )
    await wg.start()  # connects the broker (one MT5 connection per process)
    # Demo/live account.state source (Phase 9.H): shares the bridge's BrokerClient,
    # polls account_info() → publishes account.state.<id> so the SEC1 gate allows
    # trades + analytics sees equity. Publish-only (brain persists — decision #1).
    state_wg = BrokerAccountStateWinglet(account_id=account_id, broker=broker, bus_url=bus_url)
    await state_wg.start()
    _log.info("execution process for %s online (mock=%s)", account_id, use_mock)

    stop_event = asyncio.Event()

    def _on_signal() -> None:
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _on_signal)

    try:
        await stop_event.wait()
    finally:
        await state_wg.stop()
        await wg.stop()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Per-account execution process")
    parser.add_argument("--account", required=True, help="account_id (demo/live)")
    parser.add_argument("--bus-url", default="ws://127.0.0.1:7777")
    parser.add_argument(
        "--mock", action="store_true", help="use MockBrokerClient (pre-MT5 harness)"
    )
    parser.add_argument(
        "--allow-unverified-signals",
        action="store_true",
        help=(
            "run WITHOUT gate-ticket verification (audit C3). Only for a hand-driven "
            "debug session: any local process can then order through this bridge."
        ),
    )
    args = parser.parse_args(argv)
    gate_secret = os.environ.get("DESK_GATE_SECRET") or None
    if gate_secret is None and not args.allow_unverified_signals:
        # Fail closed: an execution process that cannot verify the gate must not
        # place real orders. The brain always passes the secret it minted with.
        print(
            "REFUSING TO START: DESK_GATE_SECRET is not set, so signals cannot be "
            "verified (audit C3). Start this process through the brain, or pass "
            "--allow-unverified-signals for a deliberate debug session.",
            file=sys.stderr,
        )
        sys.exit(2)
    if gate_secret is None:
        print(
            "WARNING: gate-ticket verification is DISABLED — any bus publisher can "
            "place orders through this bridge.",
            file=sys.stderr,
        )
    try:
        asyncio.run(_main(args.account, args.bus_url, use_mock=args.mock, gate_secret=gate_secret))
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":  # pragma: no cover
    main()
