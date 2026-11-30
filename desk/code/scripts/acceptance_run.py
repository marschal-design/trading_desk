"""acceptance_run — the 9.H multi-instance acceptance/dry-run runner.

Deploys a manifest's instances across demo accounts, drives them with rebased recent
candles, and prints a per-instance analytics table. Two modes:

  --mock  : in-process BrokerBridgeWinglet + MockBrokerClient per demo account, plus the
            account-state publisher + SEC1 gate — the deterministic DRY-RUN. The mock fills
            at the current replayed candle price, so per-instance R/PnL are meaningful
            (real-but-not-research). No real MT5, no subprocesses.

  --real  : per-account execution SUBPROCESS (scripts.execution_runner) with the real
            Mt5BrokerClient, launched + monitored by ExecutionSupervisor. Places REAL
            market orders on the broker. PREREQ: the terminals are already spawned, logged
            in, and AutoTrading is ON (run scripts.enable_autotrading --account <id> first).
            Persistent DBs under desk/state/dbs so the run's journals + analytics survive.

  python -m scripts.acceptance_run --mock \
      --manifest desk/deployment/manifest.json \
      --data-dir desk/deployment/replay_data --rebase-to 67000 [--limit N]

  python -m scripts.acceptance_run --real --rebase-to <live-BTC> --delay-ms 25 [--limit N]

CAVEAT (--mock): the in-process mock's trade COUNT is timing-sensitive (cramming bars
through the in-process bus), so it's a PLUMBING proof, not an authoritative analytics
source. --real (real fills) + the replay engine (reconciliation) are authoritative.

The brain wiring here is what desk_run lacks for demo/live: it populates SpawnConfig.
template_dirs from the manifest, preps platform.db (Strategy + Account rows + per-instance
overrides), and publishes a spawn_request per instance so the orchestrator spawns +
registers + arms the bridges.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
import tempfile
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
sys.path.insert(0, str(_CODE_ROOT))
sys.path.insert(0, str(_CODE_ROOT.parent))

# ruff: noqa: E402
import signal as _signal

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from bus.client import BusClient
from db.engines import make_prod_engines
from db.models import Account, Leg, Trade
from modules.broker_bridge import (
    BrokerAccountStateWinglet,
    BrokerBridgeWinglet,
    MockBrokerClient,
)
from modules.candle_importer.models import Timeframe
from modules.candle_importer.sources.mt5_live import MT5ConnectionConfig, MT5LiveBridge
from modules.candle_importer.winglet import CandleImporterWinglet, CandleSubscription
from modules.deployment import load_manifest
from modules.paper_trader import load_default_costs
from modules.prop_demo_manager.rules import ComplianceRules
from modules.risk import InstrumentSpecProvider, RiskGovernor
from modules.strategy_harness.winglet import OrchestratorWinglet
from modules.terminal_manager.terminal_paths import exe_for
from scripts.brain import (
    BrainConfig,
    assert_feed_covers_instances,
    build_full_brain,
    derive_feed_subscriptions,
)
from scripts.deploy_common import (
    _live_bar_payload,
    _prep_db,
    _print_table,
    _spawn_instances,
)
from scripts.replay_feed import load_bars, rebase_to

REPO_ROOT = _CODE_ROOT.parent.parent
DESK_ROOT = REPO_ROOT / "desk"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"
CRYPTO_RULES_PATH = DESK_ROOT / "compliance" / "crypto_rules.json"
STATE_DBS = DESK_ROOT / "state" / "dbs"
_PORT = 7799
_URL = f"ws://127.0.0.1:{_PORT}"


# ---------- DB prep ----------


# ---------- shared brain boot + spawn ----------


async def _boot_brain(
    engines,
    manifest,
    costs,
    rules,
    started: list,
    *,
    gate: bool = True,
    execution_accounts: list[str] | None = None,
):
    """Bus + the shared FULL composition (Operator Brain S1: build_full_brain), wired for a
    DEMO soak: SEC1 gate + central risk-sizing + JournalWriter + AccountStateWriter +
    Analytics, PLUS Logging/Notification/Crisis/AlertMonitor/News — winglets the soak
    historically LACKED. That closes a real safety gap (it placed demo orders with no
    kill-switch + no DD alerts) and makes the cockpit complete. Returns the BrainHandle
    (use .server / .supervisor); appends started winglets to `started` (reverse-stop).
    gate=False skips the SEC1 gate (diagnostic). execution_accounts, when given (S2), makes
    the brain launch a real MT5 subprocess per demo/live account via build_full_brain — the
    caller no longer wires the ExecutionSupervisor itself; run_mock omits this and uses its
    own in-process MockBrokerClient bridges. The candle feed is still added by the caller."""
    db_root = Path(engines.platform.url.database).parent
    initial_balances: dict[str, float] = {}
    if gate:
        # 10.E-2 + FIX#3: config-first total-DD anchor. Read each account's nominal funded
        # balance from platform.db (seeded from the manifest at _prep_db, but 10.G UI edits
        # write HERE) so an edited anchor SURVIVES a brain restart — the manifest is only
        # the initial seed, not the live source of truth.
        with Session(engines.platform) as _s:
            initial_balances = {
                a.account_id: a.initial_balance_usd
                for a in _s.execute(select(Account)).scalars().all()
                if a.initial_balance_usd is not None
            }
    brain = await build_full_brain(
        engines,
        bus_host="127.0.0.1",
        bus_port=_PORT,
        config=BrainConfig(
            rules=rules,
            cost_model=costs,
            instance_root=db_root / "instances",
            crisis_lock_path=db_root / "crisis.lock",
            template_dirs=manifest.template_dirs(REPO_ROOT),
            initial_balance=100_000.0,
            # Phase 10 (#15) — the platform sizes every instance centrally from risk%.
            risk_governor=RiskGovernor(InstrumentSpecProvider()),
            orchestrator_heartbeat_s=999.0,
            gate=gate,
            initial_balance_by_account=initial_balances,
            include_paper=False,  # demo-only soak: no paper attachment
            include_quote=False,
            include_news=True,
            execution_accounts=execution_accounts or [],  # S2: brain owns demo execution
        ),
    )
    started.extend(brain.started)
    return brain


def _require_feed_files(data_dir: Path, instrument: str) -> tuple[Path, Path]:
    """Both CSVs, or a message that says what is missing (checked before any boot)."""
    expected = [data_dir / f"{instrument}_D1.csv", data_dir / f"{instrument}_M15.csv"]
    missing = [path for path in expected if not path.is_file()]
    if missing:
        names = ", ".join(path.name for path in missing)
        raise SystemExit(
            f"replay data missing: {names}\n"
            f"  looked in {data_dir}\n"
            "  export both CSVs (columns: open_time, open, high, low, close, volume — the\n"
            "  scripts/replay_feed.py format) or point --data-dir at the folder that has them."
        )
    return expected[0], expected[1]


def _load_feed(data_dir: Path, instrument: str, rebase_to_price: float, limit: int | None):
    d1_path, m15_path = _require_feed_files(data_dir, instrument)
    d1 = load_bars(d1_path)
    m15 = rebase_to(load_bars(m15_path, limit=limit), rebase_to_price, window=96)
    print(f"[feed] D1={len(d1)} bars, M15={len(m15)} bars (rebased to {rebase_to_price:.0f})")
    return d1, m15


def _print_diag(started: list, desired) -> None:  # noqa: ANN001
    """Per-instance strategy state after the feed — did each SEE the candles + act?"""
    orch = next((w for w in started if isinstance(w, OrchestratorWinglet)), None)
    if orch is None:
        return
    print("[diag] per-instance strategy state after feed:")
    for _sid, _acc, _rt, iid in desired:
        inst = orch.orchestrator.get(iid) if orch.orchestrator.has(iid) else None
        st = inst.strategy.state if inst else {}
        print(
            f"  {iid:<40} candles_seen={st.get('candles_seen')} "
            f"last_action={st.get('last_action')} pending={st.get('pending')}"
        )


# ---------- mock dry-run (in-process) ----------


async def run_mock(
    *,
    manifest_path: Path,
    data_dir: Path,
    rebase_to_price: float,
    limit: int | None,
    rules_path: Path,
    instrument: str = "BTCUSD",
) -> int:
    # Check the feed before starting anything: a missing CSV should not boot a brain.
    _require_feed_files(data_dir, instrument)
    manifest = load_manifest(manifest_path, repo_root=REPO_ROOT)
    db_root = Path(tempfile.mkdtemp(prefix="acc9h_"))
    engines = make_prod_engines(db_root)
    desired = _prep_db(manifest, engines.platform)
    demo_accounts = [a.account_id for a in manifest.accounts if a.account_type in ("demo", "live")]
    costs = load_default_costs(DEFAULT_COSTS_PATH)
    rules = ComplianceRules.load(rules_path)
    print(f"[prep] MOCK | compliance={rules.name} (weekend_close={rules.weekend_close_required})")
    print(f"[prep] {len(desired)} instances, demo accounts={demo_accounts}, db={db_root}")

    started: list = []
    # MOCK: no execution_accounts → the brain starts NO real subprocess; we wire in-process
    # MockBrokerClient bridges below (the deterministic dry-run path stays self-contained).
    brain = await _boot_brain(engines, manifest, costs, rules, started)
    server = brain.server
    try:
        brokers: dict[str, MockBrokerClient] = {}
        for acc in demo_accounts:
            broker = MockBrokerClient(
                account_id=acc, balance=100_000.0, prices={instrument: rebase_to_price}
            )
            broker.connect()
            brokers[acc] = broker
            bridge = BrokerBridgeWinglet(
                account_id=acc,
                broker=broker,
                bus_url=_URL,
                gate_secret=brain.gate_secret,
            )
            await bridge.start()
            started.append(bridge)
            state_wg = BrokerAccountStateWinglet(
                account_id=acc, broker=broker, bus_url=_URL, poll_interval_s=1.0
            )
            await state_wg.start()
            started.append(state_wg)
        await asyncio.sleep(0.3)

        pub = BusClient(name="acc9h-pub", url=_URL)
        await pub.connect()
        await _spawn_instances(pub, desired, url=_URL)

        d1, m15 = _load_feed(data_dir, instrument, rebase_to_price, limit)
        for bar in d1:
            await pub.publish(
                f"candles.{instrument}.D1", {"symbol": instrument, "timeframe": "D1", **bar}
            )
        await asyncio.sleep(0.2)
        for i, bar in enumerate(m15):
            for b in brokers.values():
                b._prices[instrument] = bar["close"]  # mock fills at THIS bar (aligned to signal)
            await pub.publish(
                f"candles.{instrument}.M15", {"symbol": instrument, "timeframe": "M15", **bar}
            )
            await asyncio.sleep(0.003)
            if i % 1000 == 0:
                print(f"  ...fed {i}/{len(m15)} M15 bars")
        await asyncio.sleep(2.0)
        _print_diag(started, desired)
        _print_table(engines.journals, desired)
        await pub.close()
    finally:
        for wg in reversed(started):
            with contextlib.suppress(Exception):
                await wg.stop()
        await server.stop()
        engines.dispose_all()
    return 0


# ---------- real run (subprocess execution, real MT5) ----------


async def run_real(
    *,
    manifest_path: Path,
    data_dir: Path,
    rebase_to_price: float,
    limit: int | None,
    rules_path: Path,
    delay_ms: int,
    gate: bool = True,
    instrument: str = "BTCUSD",
) -> int:
    _require_feed_files(data_dir, instrument)
    manifest = load_manifest(manifest_path, repo_root=REPO_ROOT)
    STATE_DBS.mkdir(parents=True, exist_ok=True)
    engines = make_prod_engines(STATE_DBS)
    # Re-runnable: despawn-before-overrides (clean=True) so per-instance overrides survive.
    desired = _prep_db(
        manifest, engines.platform, instance_root=STATE_DBS / "instances", clean=True
    )
    # Fresh per-instance table: clear this run's instances' prior journal rows (the
    # persistent DB accumulates across runs — stale 'open' rows would pollute the table).
    with Session(engines.journals) as js:
        for _sid, _acc, _rt, iid in desired:
            tids = [t.trade_id for t in js.query(Trade).filter(Trade.instance_id == iid).all()]
            if tids:
                js.query(Leg).filter(Leg.trade_id.in_(tids)).delete(synchronize_session=False)
                js.query(Trade).filter(Trade.instance_id == iid).delete(synchronize_session=False)
        js.commit()
    demo_accounts = [a.account_id for a in manifest.accounts if a.account_type in ("demo", "live")]
    costs = load_default_costs(DEFAULT_COSTS_PATH)
    rules = ComplianceRules.load(rules_path)
    print(
        f"[prep] REAL | compliance={rules.name} (weekend_close={rules.weekend_close_required})"
        f"{'  [GATE OFF — diagnostic]' if not gate else ''}"
    )
    print(f"[prep] {len(desired)} instances, demo accounts={demo_accounts}, db={STATE_DBS}")
    print("[prep] PREREQ: terminals spawned + logged in + AutoTrading ON for these accounts.")

    started: list = []
    # S2: the brain owns demo execution — build_full_brain launches + readiness-waits one
    # MT5 subprocess per demo account (the ExecutionSupervisor lives on the handle).
    brain = await _boot_brain(
        engines, manifest, costs, rules, started, gate=gate, execution_accounts=demo_accounts
    )
    server = brain.server
    try:
        pub = BusClient(name="acc9h-pub", url=_URL)
        await pub.connect()

        # Track fills so we can flatten them through the platform at the end (the replay
        # opens trades but can't close them — exits are live-driven). Flattening via
        # close_request proves the full open→close→real-PnL→journal chain + leaves clean state.
        opened: list[tuple[str, int]] = []
        ol = BusClient(name="acc9h-opened", url=_URL)
        await ol.connect()

        async def _on_opened(env) -> None:  # noqa: ANN001
            p = env.payload
            opened.append((p.get("instance_id"), int(p.get("ticket_id", 0))))

        await ol.subscribe("strategy.trade_opened.**", _on_opened)
        await asyncio.sleep(0.1)
        await _spawn_instances(pub, desired, url=_URL)

        d1, m15 = _load_feed(data_dir, instrument, rebase_to_price, limit)
        for bar in d1:
            await pub.publish(
                f"candles.{instrument}.D1", {"symbol": instrument, "timeframe": "D1", **bar}
            )
        await asyncio.sleep(0.3)
        print(f"[feed] streaming M15 at {delay_ms}ms/bar — REAL orders will appear in MT5...")
        for i, bar in enumerate(m15):
            await pub.publish(
                f"candles.{instrument}.M15", {"symbol": instrument, "timeframe": "M15", **bar}
            )
            if delay_ms > 0:
                await asyncio.sleep(delay_ms / 1000.0)
            else:
                await asyncio.sleep(0.003)
            if i % 500 == 0:
                print(f"  ...fed {i}/{len(m15)} M15 bars")
        await asyncio.sleep(3.0)  # final drain for in-flight fills

        # Flatten: close every opened position via the platform's close_request → bridge
        # → trade_closed → JournalWriter (real PnL). Proves the close chain + no orphans.
        if opened:
            print(f"[flatten] closing {len(opened)} open position(s) via platform close_request...")
            for iid, ticket in opened:
                await pub.publish(
                    f"strategy.close_request.{iid}",
                    {
                        "instance_id": iid,
                        "ticket": ticket,
                        "reason": "acceptance_flatten",
                        "fraction": 1.0,
                    },
                )
            await asyncio.sleep(4.0)  # drain closes + JournalWriter persistence
        await ol.close()

        _print_diag(started, desired)
        _print_table(engines.journals, desired)
        await pub.close()
    finally:
        if brain.supervisor is not None:
            with contextlib.suppress(Exception):
                await brain.supervisor.stop_all()
        for wg in reversed(started):
            with contextlib.suppress(Exception):
                await wg.stop()
        await server.stop()
        engines.dispose_all()
    return 0


# ---------- live soak (real-time candles, real MT5, indefinite, no flatten) ----------


async def run_live(
    *,
    manifest_path: Path,
    rules_path: Path,
    candle_account: str = "ic_demo_1",
    seed_d1: int = 120,
    seed_m15: int = 600,
    summary_every_s: float = 300.0,
    max_minutes: float | None = None,
    instruments: list[str] | None = None,
) -> int:
    """STEP 1 of the L5 soak: live real-time candles → strategies → real orders that open + close
    on their own merits. Indefinite (Ctrl-C). NO flatten — trades play out via SL/TP. PREREQ: the
    demo execution terminals are up + logged in + AutoTrading ON (run enable_autotrading first).

    `instruments` are the symbols to seed + feed live (one MT5 connection on candle_account
    serves all of them). Multi-instrument since the soak may stack e.g. BTCUSD + ETHUSD."""
    manifest = load_manifest(manifest_path, repo_root=REPO_ROOT)
    # Regie (S1.5): DERIVE the candle feed from the instances — feed exactly the
    # (instrument, timeframe) every instance's template declares it needs. `instruments`,
    # when given, is a FILTER; the fail-closed coherence guard then raises if the filter
    # would drop a symbol some instance needs (the silent-no-candles footgun). No arg =
    # feed everything the manifest needs (the conductor derives it; it isn't hand-set).
    feed_pairs = derive_feed_subscriptions(manifest, REPO_ROOT)
    if instruments:
        wanted = {s.upper() for s in instruments}
        feed_pairs = [(i, tf) for (i, tf) in feed_pairs if i.upper() in wanted]
    assert_feed_covers_instances(manifest, REPO_ROOT, feed_pairs)
    instruments = sorted({i for (i, _tf) in feed_pairs})
    STATE_DBS.mkdir(parents=True, exist_ok=True)
    engines = make_prod_engines(STATE_DBS)
    desired = _prep_db(
        manifest, engines.platform, instance_root=STATE_DBS / "instances", clean=True
    )
    with Session(engines.journals) as js:  # fresh table for this soak
        for _sid, _acc, _rt, iid in desired:
            tids = [t.trade_id for t in js.query(Trade).filter(Trade.instance_id == iid).all()]
            if tids:
                js.query(Leg).filter(Leg.trade_id.in_(tids)).delete(synchronize_session=False)
                js.query(Trade).filter(Trade.instance_id == iid).delete(synchronize_session=False)
        js.commit()
    demo_accounts = [a.account_id for a in manifest.accounts if a.account_type in ("demo", "live")]
    costs = load_default_costs(DEFAULT_COSTS_PATH)
    rules = ComplianceRules.load(rules_path)
    print(
        f"[prep] LIVE SOAK | compliance={rules.name} | demo={demo_accounts} | "
        f"candle-feed={candle_account} | instruments={instruments}"
    )
    print("[prep] PREREQ: demo terminals up + logged in + AutoTrading ON (enable_autotrading).")

    # Candle-feed connection (self-launches + logs in candle_account; read-only candle data).
    cred_eng = create_engine(f"sqlite:///{STATE_DBS / 'credentials.db'}", future=True)
    from modules.credential_manager.module import CredentialManager

    mgr = CredentialManager(engine=cred_eng)
    feed = MT5LiveBridge(
        config=MT5ConnectionConfig(
            account_id=candle_account,
            exe_path=Path(exe_for(candle_account)),
            login=int(mgr.get(f"{candle_account}_mt5_login").decode()),
            password=mgr.get(f"{candle_account}_mt5_password").decode(),
            server=mgr.get(f"{candle_account}_mt5_server").decode(),
            broker_id="ic_markets",
        )
    )

    started: list = []
    # S2: the brain owns demo execution — build_full_brain launches + readiness-waits one
    # MT5 subprocess per demo account (the ExecutionSupervisor lives on the handle).
    brain = await _boot_brain(
        engines, manifest, costs, rules, started, gate=True, execution_accounts=demo_accounts
    )
    server = brain.server
    cap_hb_task: asyncio.Task | None = None
    try:
        pub = BusClient(name="soak-pub", url=_URL)
        await pub.connect()

        # Helper capability status (S1.5): credential-manager + terminal-manager are
        # libraries, not winglets (no heartbeat loop). We just used both — built creds +
        # resolved/launched the feed terminal — so emit a periodic heartbeat so their UI LED
        # is reliably green even for a cockpit that connects AFTER boot (same self-healing
        # role the 5s winglet heartbeat plays for real winglets).
        async def _capability_heartbeat() -> None:
            while True:
                for cap in ("credential-manager", "terminal-manager"):
                    with contextlib.suppress(Exception):
                        await pub.publish(f"winglet.{cap}.heartbeat", {"state": "running"})
                await asyncio.sleep(20.0)

        cap_hb_task = asyncio.create_task(_capability_heartbeat(), name="capability-heartbeat")
        await _spawn_instances(pub, desired, url=_URL)

        # SEED recent history (REAL recent prices, no rebase) so the day-classifier + intraday
        # lookback warm up; a trade firing on the last seed bar is near live → valid stops. D1
        # is seeded first per instrument (the classifier needs daily history before intraday).
        tfs_by_instr: dict[str, list[str]] = {}
        for instr, tf in feed_pairs:
            tfs_by_instr.setdefault(instr, []).append(tf)
        print(f"[seed] pulling recent history for {feed_pairs} from {candle_account}...")
        feed.ensure_connected()
        for instr, tfs in tfs_by_instr.items():
            counts: list[str] = []
            for tf in sorted(tfs, key=lambda t: 0 if t == "D1" else 1):  # D1 first
                n = seed_d1 if tf == "D1" else seed_m15
                bars = feed.pull_recent(symbol=instr, timeframe=Timeframe(tf), n_bars=n)
                for b in bars:
                    await pub.publish(f"candles.{instr}.{tf}", _live_bar_payload(b, instr))
                    await asyncio.sleep(0.005)
                await asyncio.sleep(0.2)
                counts.append(f"{len(bars)} {tf}")
            print(f"[seed]   {instr}: " + " + ".join(counts))
        await asyncio.sleep(2.0)
        print("[seed] done. Going LIVE.")

        # LIVE feed: new bars as they close, ALL derived (instrument, timeframe) pairs.
        subs = [CandleSubscription(instrument=i, timeframe=Timeframe(tf)) for i, tf in feed_pairs]
        candle_wg = CandleImporterWinglet(
            live_source=feed, broker_id="ic_markets", bus_url=_URL, subscriptions=subs
        )
        await candle_wg.start()
        started.append(candle_wg)
        bound = f" (auto-stop in {max_minutes:.0f} min)" if max_minutes else " (Ctrl-C to stop)"
        print(f"[live] streaming LIVE candles{bound}. NO flatten (trades play out).")

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for s in (_signal.SIGINT, _signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(s, stop.set)
        deadline = (loop.time() + max_minutes * 60) if max_minutes else None
        while not stop.is_set():
            if deadline is not None and loop.time() >= deadline:
                print("[live] max-minutes reached — stopping (positions stay open).")
                break
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=summary_every_s)
            _print_table(engines.journals, desired)  # periodic per-instance summary
        if cap_hb_task is not None:
            cap_hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await cap_hb_task
            cap_hb_task = None
        await pub.close()
    finally:
        # NO flatten — open trades persist with their server-side SL/TP (the soak's whole point).
        if cap_hb_task is not None:
            cap_hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await cap_hb_task
        if brain.supervisor is not None:
            with contextlib.suppress(Exception):
                await brain.supervisor.stop_all()
        for wg in reversed(started):
            with contextlib.suppress(Exception):
                await wg.stop()
        await server.stop()
        engines.dispose_all()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="acceptance_run", description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--mock", action="store_true", help="in-process mock dry-run (no real MT5)")
    mode.add_argument("--real", action="store_true", help="real MT5 subprocess execution (replay)")
    mode.add_argument(
        "--live", action="store_true", help="L5 soak: live candles, real MT5, no flatten"
    )
    p.add_argument("--manifest", type=Path, default=DESK_ROOT / "deployment" / "manifest.json")
    p.add_argument("--data-dir", type=Path, default=DESK_ROOT / "deployment" / "replay_data")
    p.add_argument("--rebase-to", type=float, default=67000.0)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument(
        "--delay-ms", type=int, default=25, help="(real) ms per bar so fills are watchable"
    )
    p.add_argument(
        "--rules",
        type=Path,
        default=CRYPTO_RULES_PATH,
        help="compliance profile JSON (default: crypto, no weekend-close)",
    )
    p.add_argument(
        "--no-gate",
        action="store_true",
        help="(real) skip the SEC1 compliance gate — diagnostic only",
    )
    p.add_argument(
        "--candle-account", default="ic_demo_1", help="(live) MT5 account for the candle feed"
    )
    p.add_argument(
        "--seed-d1", type=int, default=120, help="(live) D1 bars to seed before going live"
    )
    p.add_argument("--seed-m15", type=int, default=600, help="(live) M15 warmup bars to seed")
    p.add_argument(
        "--minutes",
        type=float,
        default=None,
        help="(live) auto-stop after N minutes (default: run until Ctrl-C)",
    )
    p.add_argument(
        "--instruments",
        default="",
        help="(live) OPTIONAL comma-separated symbol FILTER (e.g. BTCUSD,ETHUSD). "
        "Default empty = derive the full feed from the manifest's instances.",
    )
    args = p.parse_args(argv)
    if args.mock:
        return asyncio.run(
            run_mock(
                manifest_path=args.manifest,
                data_dir=args.data_dir,
                rebase_to_price=args.rebase_to,
                limit=args.limit,
                rules_path=args.rules,
            )
        )
    if args.live:
        instruments = [s.strip() for s in args.instruments.split(",") if s.strip()]
        return asyncio.run(
            run_live(
                manifest_path=args.manifest,
                rules_path=args.rules,
                candle_account=args.candle_account,
                seed_d1=args.seed_d1,
                seed_m15=args.seed_m15,
                max_minutes=args.minutes,
                instruments=instruments,
            )
        )
    return asyncio.run(
        run_real(
            manifest_path=args.manifest,
            data_dir=args.data_dir,
            rebase_to_price=args.rebase_to,
            limit=args.limit,
            rules_path=args.rules,
            delay_ms=args.delay_ms,
            gate=not args.no_gate,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
