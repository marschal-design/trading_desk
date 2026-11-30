"""operator — the unified operator brain entry (Operator Brain S3).

ONE brain = the full winglet composition + a pluggable execution attachment, driven by a
deployment manifest that may MIX account types:

  - paper accounts   -> in-process PaperTrader (include_paper)
  - demo/live accounts -> one MT5 subprocess each (execution_accounts -> ExecutionSupervisor)

Both run together, so the cockpit observes ONE brain and shows the COMPLETE picture (paper +
demo side by side, with the gate / risk-sizing / alerts / news / module-LEDs all live). This
is the operator vision from desk/OPERATOR_BRAIN.md — not "desk_run (paper) vs the soak (demo)"
but one brain. `acceptance_run --mock/--replay` stays the deterministic CI runner (validation
!= live execution); this is the live brain.

Run (PREREQ for demo fills: the demo MT5 terminals up + logged in + AutoTrading ON):
    python -m scripts.operator                         # uses deployment/operator.json
    python -m scripts.operator --manifest <path>       # any mixed-type manifest

The brain runs INDEPENDENT of the UI (the non-negotiable): start it detached; the cockpit is
a pure observer (run_ui.ps1 -Brain operator). Closing the cockpit never stops it.

The small stateless deploy helpers (_prep_db / _spawn_instances / _live_bar_payload /
_print_table) live in the neutral `scripts/deploy_common` (S5) — both this operator and
acceptance_run import them from there, so the prod brain no longer depends on the CI runner.
(A remaining tidy-up: the seed/feed loop here still mirrors acceptance_run.run_live's — a
future dedupe, low priority.)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal as _signal
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
sys.path.insert(0, str(_CODE_ROOT))
sys.path.insert(0, str(_CODE_ROOT.parent))

# ruff: noqa: E402
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from bus.client import BusClient
from db.engines import make_prod_engines, operator_db_root
from db.models import Account, Leg, Trade
from db.roots import warn_if_stale_root
from modules.candle_importer.models import Timeframe
from modules.candle_importer.sources.mt5_live import MT5ConnectionConfig, MT5LiveBridge
from modules.candle_importer.winglet import CandleImporterWinglet, CandleSubscription
from modules.deployment import load_manifest
from modules.paper_trader import load_default_costs
from modules.prop_demo_manager.rules import ComplianceRules
from modules.risk import InstrumentSpecProvider, RiskGovernor
from modules.strategy_harness.bundled import ensure_registered
from modules.telegram_bot.winglet import TelegramBotWinglet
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

REPO_ROOT = _CODE_ROOT.parent.parent
DESK_ROOT = REPO_ROOT / "desk"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"
CRYPTO_RULES_PATH = DESK_ROOT / "compliance" / "crypto_rules.json"
DEFAULT_MANIFEST = DESK_ROOT / "deployment" / "operator.json"
OPERATOR_DBS = operator_db_root()
# Credentials (DPAPI) are SHARED infra, not per-brain — the candle feed self-launches the
# feed account from here. (Demo execution subprocesses need NO creds: they attach to the
# already-running, logged-in terminals via exe_for.)
CREDENTIALS_DB = DESK_ROOT / "state" / "dbs" / "credentials.db"
_HOST = "127.0.0.1"
_PORT = 7777
_URL = f"ws://{_HOST}:{_PORT}"


async def run_operator(
    *,
    manifest_path: Path,
    rules_path: Path,
    candle_account: str = "ic_demo_1",
    seed_d1: int = 120,
    seed_m15: int = 600,
    summary_every_s: float = 300.0,
    max_minutes: float | None = None,
    clean: bool = False,
) -> int:
    """Boot ONE operator brain from a (possibly mixed-type) manifest and run it live.

    paper accounts -> PaperTrader (in-process); demo/live -> MT5 subprocesses. The candle
    feed is DERIVED from the instances (S1.5) and coherence-checked before going live. NO
    flatten — trades play out on their own merits.

    PERSISTENCE (V1 A0): the base mode is **persistent** — DBs are reused, instances are
    reloaded in place (folder/magic/state.json kept, state restored on start), and journals
    are NOT wiped. So the brain survives a restart/reboot without losing live trading state.
    `clean=True` (opt-in, `--clean`) is the old fresh-run behaviour: despawn + wipe this
    manifest's instances + their journal rows before spawning — handy for a clean test run."""
    manifest = load_manifest(manifest_path, repo_root=REPO_ROOT)
    feed_pairs = derive_feed_subscriptions(manifest, REPO_ROOT)
    assert_feed_covers_instances(manifest, REPO_ROOT, feed_pairs)
    paper_accounts = [a.account_id for a in manifest.accounts if a.account_type == "paper"]
    demo_accounts = [a.account_id for a in manifest.accounts if a.account_type in ("demo", "live")]

    OPERATOR_DBS.mkdir(parents=True, exist_ok=True)
    engines = make_prod_engines(OPERATOR_DBS)
    warn_if_stale_root(OPERATOR_DBS)
    desired = _prep_db(
        manifest, engines.platform, instance_root=OPERATOR_DBS / "instances", clean=clean
    )
    # First-run: the cockpit lists strategies from platform.db; register every bundled
    # template (idempotent) so a fresh operator install shows them too.
    try:
        registered = ensure_registered(engines.platform)
        print(f"[operator] bundled strategies registered: {len(registered)}")
    except Exception as exc:  # noqa: BLE001 — never block the brain on this
        print(f"[operator] WARNING bundled strategy registration failed: {exc}", file=sys.stderr)
    if clean:  # opt-in fresh run: wipe this manifest's journal rows. Persistent boot keeps them.
        with Session(engines.journals) as js:
            for _sid, _acc, _rt, iid in desired:
                tids = [t.trade_id for t in js.query(Trade).filter(Trade.instance_id == iid).all()]
                if tids:
                    js.query(Leg).filter(Leg.trade_id.in_(tids)).delete(synchronize_session=False)
                    js.query(Trade).filter(Trade.instance_id == iid).delete(
                        synchronize_session=False
                    )
            js.commit()

    costs = load_default_costs(DEFAULT_COSTS_PATH)
    rules = ComplianceRules.load(rules_path)
    with Session(engines.platform) as _s:  # config-first total-DD anchor (10.C/FIX#3)
        initial_balances = {
            a.account_id: a.initial_balance_usd
            for a in _s.execute(select(Account)).scalars().all()
            if a.initial_balance_usd is not None
        }
    print(
        f"[operator] mode={'CLEAN (wipe+fresh)' if clean else 'PERSISTENT (reuse+reload+recover)'} "
        f"| compliance={rules.name} | paper={paper_accounts} | demo={demo_accounts} "
        f"| candle-feed={candle_account} | feed={feed_pairs}"
    )
    if demo_accounts:
        print("[operator] PREREQ for demo fills: those terminals up + logged in + AutoTrading ON.")

    # Candle feed (self-launches + logs in candle_account; read-only candle data).
    # Fail soft on a crisis lock: `mgr.get` raises CredentialAccessDenied while
    # crisis.lock exists. Crashing here made the operator brain unbootable exactly
    # when the operator needed the cockpit to clear the lock (audit H7).
    cred_eng = create_engine(f"sqlite:///{CREDENTIALS_DB}", future=True)
    from modules.credential_manager.module import CredentialAccessDenied, CredentialManager

    mgr = CredentialManager(engine=cred_eng)
    try:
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
    except CredentialAccessDenied as e:
        feed = None
        print(f"[operator] DEGRADED: no candle feed — {e}. Clear the crisis lock to resume.")
    except (KeyError, FileNotFoundError) as e:
        feed = None
        print(f"[operator] DEGRADED: no candle feed — credentials missing ({e}).")

    started: list = []
    # ONE brain: full composition + paper (if any paper account) + demo subprocesses
    # (execution_accounts). build_full_brain owns boot order, singletons, gate/risk wiring,
    # AND launches + readiness-waits the demo execution subprocesses (S2).
    brain = await build_full_brain(
        engines,
        bus_host=_HOST,
        bus_port=_PORT,
        config=BrainConfig(
            rules=rules,
            cost_model=costs,
            instance_root=OPERATOR_DBS / "instances",
            crisis_lock_path=OPERATOR_DBS / "crisis.lock",
            template_dirs=manifest.template_dirs(REPO_ROOT),
            initial_balance=100_000.0,
            risk_governor=RiskGovernor(InstrumentSpecProvider()),
            orchestrator_heartbeat_s=999.0,
            gate=True,
            enforce_news_restriction=True,  # S4: gate blocks new orders in a news window
            initial_balance_by_account=initial_balances,
            include_paper=bool(paper_accounts),
            include_quote=bool(paper_accounts),
            include_news=True,
            include_admin=True,  # G: audit cron + chat (/ask) + watchdog
            execution_accounts=demo_accounts,
            db_root=OPERATOR_DBS,
        ),
    )
    started = brain.started
    server = brain.server

    # Telegram (V1 B): the bot winglet consumes notify.send.telegram (NotificationModule
    # already routes there) + serves /status /kill_all /resume /ask etc. Gated on DPAPI
    # creds — skipped (with a log line) if the token/admin aren't set, so a creds-less box
    # still runs. Store via setup_credentials: telegram_bot_token + telegram_admin_user_id.
    if mgr.has_active("telegram_bot_token") and mgr.has_active("telegram_admin_user_id"):
        tg = TelegramBotWinglet(
            bot_token=mgr.get("telegram_bot_token").decode(),
            admin_user_id=int(mgr.get("telegram_admin_user_id").decode()),
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            analytics_engine=engines.analytics,
            bus_url=_URL,
        )
        await tg.start()
        started.append(tg)
        print("[operator] telegram-bot ONLINE (outbound alerts + /status /kill_all /resume /ask).")
    else:
        print(
            "[operator] telegram-bot disabled (no telegram_bot_token/telegram_admin_user_id creds)."
        )

    cap_hb_task: asyncio.Task | None = None
    try:
        pub = BusClient(name="operator-pub", url=_URL)
        await pub.connect()

        # Helper capability LEDs (S1.5): credential-manager + terminal-manager are libraries,
        # not winglets — emit a periodic heartbeat so their UI LED stays green.
        async def _capability_heartbeat() -> None:
            while True:
                for cap in ("credential-manager", "terminal-manager"):
                    with contextlib.suppress(Exception):
                        await pub.publish(f"winglet.{cap}.heartbeat", {"state": "running"})
                await asyncio.sleep(20.0)

        cap_hb_task = asyncio.create_task(_capability_heartbeat(), name="capability-heartbeat")
        # PERSISTENT boot (default): allow_existing → reload instances in place + restore
        # state.json. clean run → spawn fresh. operator bus (:7777), not soak :7799.
        await _spawn_instances(pub, desired, url=_URL, allow_existing=not clean)

        # SEED recent history per derived pair (D1 first so the classifier warms first).
        tfs_by_instr: dict[str, list[str]] = {}
        for instr, tf in feed_pairs:
            tfs_by_instr.setdefault(instr, []).append(tf)
        if feed is None:
            # Degraded boot (crisis lock / missing creds): skip the feed entirely so
            # the cockpit can come up and the crisis can be cleared (audit H7).
            print("[seed] SKIPPED — no candle feed (degraded boot)")
        else:
            print(f"[seed] pulling recent history for {feed_pairs} from {candle_account}...")
            feed.ensure_connected()
            for instr, tfs in tfs_by_instr.items():
                counts: list[str] = []
                for tf in sorted(tfs, key=lambda t: 0 if t == "D1" else 1):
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

        # LIVE feed — all derived (instrument, timeframe) pairs.
        if feed is None:
            print("[live] SKIPPED — no candle feed; brain is up for observation only.")
        else:
            subs = [
                CandleSubscription(instrument=i, timeframe=Timeframe(tf)) for i, tf in feed_pairs
            ]
            candle_wg = CandleImporterWinglet(
                live_source=feed, broker_id="ic_markets", bus_url=_URL, subscriptions=subs
            )
            await candle_wg.start()
            started.append(candle_wg)
            bound = f" (auto-stop in {max_minutes:.0f} min)" if max_minutes else " (Ctrl-C to stop)"
            print(
                f"[live] operator brain streaming LIVE candles{bound}. Paper + demo in one brain."
            )

        # The composition this entry point starts is complete — including the
        # degraded, feed-less boot, which is a legitimate ready state that the
        # cockpit must be able to see (and clear the crisis from).
        if brain.runtime is not None:
            brain.runtime.mark_boot_complete()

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
            _print_table(engines.journals, desired)
        if cap_hb_task is not None:
            cap_hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await cap_hb_task
            cap_hb_task = None
        await pub.close()
    finally:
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
    p = argparse.ArgumentParser(prog="operator", description=__doc__)
    p.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST,
        help="mixed-type deployment manifest (default: deployment/operator.json)",
    )
    p.add_argument(
        "--rules",
        type=Path,
        default=CRYPTO_RULES_PATH,
        help="compliance profile JSON (default: crypto-24-7)",
    )
    p.add_argument("--candle-account", default="ic_demo_1", help="MT5 account for the candle feed")
    p.add_argument("--seed-d1", type=int, default=120)
    p.add_argument("--seed-m15", type=int, default=600)
    p.add_argument(
        "--minutes",
        type=float,
        default=None,
        help="auto-stop after N minutes (default: run until Ctrl-C)",
    )
    p.add_argument(
        "--clean",
        action="store_true",
        help="OPT-IN fresh run: despawn + wipe this manifest's instances + journal "
        "rows before spawning. Default is PERSISTENT (reuse DBs, reload "
        "in place, restore state — survives a restart).",
    )
    args = p.parse_args(argv)
    return asyncio.run(
        run_operator(
            manifest_path=args.manifest,
            rules_path=args.rules,
            candle_account=args.candle_account,
            seed_d1=args.seed_d1,
            seed_m15=args.seed_m15,
            max_minutes=args.minutes,
            clean=args.clean,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
