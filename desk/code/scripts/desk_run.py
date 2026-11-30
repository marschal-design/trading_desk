"""desk_run — paper-pilot startup script (Phase 6e.2, A7).

LEGACY (Operator Brain S5): superseded by `scripts/operator.py` — the unified brain that
runs paper AND demo together from a mixed-type manifest. `desk_run` remains the simple
paper-only pilot with an env-var MT5 candle feed + PaperLifecycle auto-spawn (no manifest /
no demo subprocesses), so it's kept for that lightweight case. For the full cockpit picture
use `run_ui.ps1 -Brain operator`. (Fully retiring desk_run = teaching the operator a
no-MT5/env-feed paper-only mode — a future cleanup.) It already delegates composition to
`build_full_brain` (S1), so there is no winglet-set duplication.

Boots the platform against **persistent** SQLite databases (not a fresh
temp dir per session — that's `dev_runner.py`). Sequenced winglet boot
respects A10: PaperTraderWinglet starts BEFORE OrchestratorWinglet so the
state-recovery republish path has subscribers.

### Scope

This is the **paper-pilot MVP** boot — Phase 7 sub-7k (V17 SOL Liquidity
Sweep Reversion paper-trade pilot on FTMO Demo). It wires the winglets
you actually need:

  BusServer
  LoggingModuleWinglet         — persist log/audit events
  NotificationModuleWinglet    — fan-out for notify.send
  CrisisModuleWinglet          — kill_all / clear gateway
  PaperTraderWinglet           — paper fills (BEFORE orchestrator, A10)
  OrchestratorWinglet          — strategy spawn / manage / lifecycle
  AnalyticsWinglet             — UI + telegram analytics queries
  PaperLifecycleWinglet        — auto-spawn approved strategies on paper
  NewsImporterWinglet          — FTMO calendar poller (real, not stubbed)
  CandleImporterWinglet        — MT5 live bridge (optional, gated on env)
                                 Started LAST among bus modules so all
                                 candle subscribers (paper-trader, etc)
                                 are listening before the first bar fires.
  TelegramBotWinglet           — optional, gated on env var

Multi-broker: one CandleImporterWinglet per broker process (MetaTrader5
package has global state — one connection per process). For pilot we boot
ONE broker. Multi-broker = multi-process supervisor, post-MVP.

Winglets NOT in this scope (will be added per pilot needs):
  account-state    — only used for broker (demo/live) accounts; paper-pilot
                     surface for stats is the analytics `strategy_stats`
                     query (paper-as-statistics, 6e.1).
  terminal-manager / credential-manager / prop-demo-manager — broker-side
  claude-cli-admin — chat command, not load-bearing
  strategy-grouping — config-time helper

### Configuration (env vars)

Core:
  DESK_DB_ROOT          — directory for the 6 SQLite files
                          (default: ./desk-data)
  DESK_BUS_HOST         — bus bind host (default: 127.0.0.1)
  DESK_BUS_PORT         — bus port      (default: 7777)
  DESK_LOG_DIR          — file logging directory
                          (default: <DESK_DB_ROOT>/logs)
  DESK_CRISIS_LOCK_PATH — crisis-lock file
                          (default: <DESK_DB_ROOT>/crisis.lock)

Telegram (optional — winglet skipped if any unset):
  DESK_TELEGRAM_TOKEN     — bot token
  DESK_TELEGRAM_ADMIN_ID  — admin user id

MT5 candle importer (optional — winglet skipped if any of the first 5 unset):
  DESK_MT5_BROKER       — broker_id label (e.g. "ftmo", "ic_markets")
  DESK_MT5_EXE          — full path to terminal64.exe
  DESK_MT5_LOGIN        — account login number
  DESK_MT5_PASSWORD     — account password (cleartext in env — pilot only;
                          for prod-grade, fetch from credentials.db
                          via credential-manager — Phase 7 work)
  DESK_MT5_SERVER       — broker server name (e.g. "FTMO-Demo")
  DESK_CANDLE_INSTRUMENTS — comma-separated, default "AUDUSD"
  DESK_CANDLE_TIMEFRAMES  — comma-separated, default "M15,H1"

### Run

  cd desk-platform/desk/code
  .venv/Scripts/python.exe -m scripts.desk_run

Ctrl-C triggers graceful shutdown (reverse-of-boot teardown).

### Restart semantics

This script does **not** implement per-winglet restart-on-crash. If a
winglet raises during `start()`, the script aborts (fail-fast). For
production-grade supervision we rely on the OS-level wrapper (Windows
Task Scheduler / systemd "Restart=on-failure"). Use the accompanying
`scripts/desk_run.bat` to register a Task Scheduler entry.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Repo-root import shim (matches dev_runner.py)
_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
sys.path.insert(0, str(_CODE_ROOT))
# Phase 7+: `desk/` on path so `strategies._shared.<helper>` resolves for templates
# that declare `shared_library_deps`. `_CODE_ROOT.parent` = `desk/`.
sys.path.insert(0, str(_CODE_ROOT.parent))

# ruff: noqa: E402 — sys.path tweak must come before package imports
from bus.server import BusServer
from db.engines import ProdEngines, make_prod_engines, run_db_root
from db.roots import warn_if_stale_root
from modules.candle_importer.models import Timeframe
from modules.candle_importer.sources.mt5_live import MT5ConnectionConfig, MT5LiveBridge
from modules.candle_importer.winglet import CandleImporterWinglet, CandleSubscription
from modules.paper_lifecycle.winglet import PaperLifecycleWinglet
from modules.paper_trader import load_default_costs
from modules.prop_demo_manager.rules import ComplianceRules
from modules.strategy_harness.bundled import (
    ensure_paper_account,
    ensure_registered,
    strategies_root,
)
from modules.strategy_harness.bundled import (
    template_dirs as bundled_template_dirs,
)
from modules.telegram_bot.winglet import TelegramBotWinglet
from scripts.brain import BrainConfig, build_full_brain
from winglets.base import BaseWinglet

_log = logging.getLogger("desk_run")

REPO_ROOT = _CODE_ROOT.parent.parent
DESK_ROOT = REPO_ROOT / "desk"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"
COMPLIANCE_RULES_PATH = DESK_ROOT / "compliance" / "ftmo_rules.json"


def _setup_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "desk.log"

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    # Console
    sh = logging.StreamHandler()
    sh.setFormatter(logging.Formatter("%(asctime)s %(name)-30s %(levelname)-7s %(message)s"))
    root.addHandler(sh)
    # File (rotating: 10MB × 5)
    fh = RotatingFileHandler(log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(name)-30s %(levelname)-7s %(message)s"))
    root.addHandler(fh)


def _read_config() -> dict:
    db_root = run_db_root()
    return {
        "db_root": db_root,
        "bus_host": os.environ.get("DESK_BUS_HOST", "127.0.0.1"),
        "bus_port": int(os.environ.get("DESK_BUS_PORT", "7777")),
        "log_dir": Path(os.environ.get("DESK_LOG_DIR", str(db_root / "logs"))).resolve(),
        "crisis_lock_path": Path(
            os.environ.get("DESK_CRISIS_LOCK_PATH", str(db_root / "crisis.lock"))
        ).resolve(),
        "telegram_token": os.environ.get("DESK_TELEGRAM_TOKEN"),
        "telegram_admin_id": os.environ.get("DESK_TELEGRAM_ADMIN_ID"),
        "mt5_broker": os.environ.get("DESK_MT5_BROKER"),
        "mt5_exe": os.environ.get("DESK_MT5_EXE"),
        "mt5_login": os.environ.get("DESK_MT5_LOGIN"),
        "mt5_password": os.environ.get("DESK_MT5_PASSWORD"),
        "mt5_server": os.environ.get("DESK_MT5_SERVER"),
        "candle_instruments": os.environ.get("DESK_CANDLE_INSTRUMENTS", "AUDUSD"),
        "candle_timeframes": os.environ.get("DESK_CANDLE_TIMEFRAMES", "M15,H1"),
    }


def _build_candle_subscriptions(
    instruments_csv: str, timeframes_csv: str
) -> list[CandleSubscription]:
    """Cross-product of instruments × timeframes → CandleSubscription list."""
    instruments = [s.strip().upper() for s in instruments_csv.split(",") if s.strip()]
    timeframes = [Timeframe(s.strip().upper()) for s in timeframes_csv.split(",") if s.strip()]
    return [CandleSubscription(instrument=i, timeframe=t) for i in instruments for t in timeframes]


async def _boot(cfg: dict, engines: ProdEngines) -> tuple[BusServer, list[BaseWinglet]]:
    """Boot bus + winglets. Delegates the shared FULL composition to build_full_brain
    (the conductor — see scripts/brain.py / OPERATOR_BRAIN.md), then adds the paper-pilot
    extras (paper auto-spawn + MT5 candle feed + Telegram). Returns the bus + the started
    winglets (in start-order; caller stops in reverse).

    Paper pilot specifics: include_paper/include_quote ON (paper execution + handle
    warming), risk_governor OFF (legacy lots pass-through — V3 flips this in the operator),
    FTMO-strict rules, initial_balance 10k.
    """
    costs = load_default_costs(DEFAULT_COSTS_PATH)
    compliance_rules = ComplianceRules.load(COMPLIANCE_RULES_PATH)

    brain = await build_full_brain(
        engines,
        bus_host=cfg["bus_host"],
        bus_port=cfg["bus_port"],
        config=BrainConfig(
            rules=compliance_rules,
            cost_model=costs,
            instance_root=cfg["db_root"] / "instances",
            crisis_lock_path=cfg["crisis_lock_path"],
            template_dirs=bundled_template_dirs(),
            templates_root=strategies_root(),
            initial_balance=10_000.0,
            risk_governor=None,  # paper pilot: legacy lots pass-through (V3 flips this later)
            include_paper=True,
            include_quote=True,
            include_news=True,
            shutdown_event=cfg.get("shutdown_event"),
            db_root=cfg["db_root"],
        ),
    )
    server = brain.server
    started = brain.started
    bus_url = f"ws://{cfg['bus_host']}:{cfg['bus_port']}"

    async def _start(wg: BaseWinglet) -> None:
        await wg.start()
        started.append(wg)

    # PaperLifecycleWinglet — auto-spawn approved strategies on paper at boot. (Paper-only
    # policy → caller-owned, not part of the shared composition.)
    await _start(PaperLifecycleWinglet(analytics_engine=engines.analytics, bus_url=bus_url))

    # CandleImporterWinglet — MT5 live bridge. Started LAST so all candle subscribers
    # (paper-trader, orchestrator via strategies) are listening before the first bar fires.
    # Gated on the full MT5 env-var set being present.
    mt5_env = (
        cfg["mt5_broker"],
        cfg["mt5_exe"],
        cfg["mt5_login"],
        cfg["mt5_password"],
        cfg["mt5_server"],
    )
    if all(mt5_env):
        try:
            subs = _build_candle_subscriptions(cfg["candle_instruments"], cfg["candle_timeframes"])
            bridge = MT5LiveBridge(
                config=MT5ConnectionConfig(
                    account_id=f"{cfg['mt5_broker']}_candle_feed",
                    exe_path=Path(cfg["mt5_exe"]),
                    login=int(cfg["mt5_login"]),
                    password=cfg["mt5_password"],
                    server=cfg["mt5_server"],
                    broker_id=cfg["mt5_broker"],
                ),
            )
            await _start(
                CandleImporterWinglet(
                    live_source=bridge,
                    subscriptions=subs,
                    broker_id=cfg["mt5_broker"],
                    bus_url=bus_url,
                )
            )
            _log.info(
                "CandleImporterWinglet started (broker=%s, %d subscriptions: %s)",
                cfg["mt5_broker"],
                len(subs),
                ", ".join(f"{s.instrument}.{s.timeframe.value}" for s in subs),
            )
        except (ValueError, RuntimeError, OSError) as e:
            _log.error(
                "CandleImporterWinglet failed to start: %s — continuing without live candles", e
            )
    else:
        _log.info(
            "Candle-importer disabled: set DESK_MT5_BROKER + DESK_MT5_EXE + "
            "DESK_MT5_LOGIN + DESK_MT5_PASSWORD + DESK_MT5_SERVER to enable"
        )

    # TelegramBotWinglet — gated on env vars.
    token = cfg["telegram_token"]
    admin_id = cfg["telegram_admin_id"]
    if token and admin_id:
        try:
            await _start(
                TelegramBotWinglet(
                    bot_token=token,
                    admin_user_id=int(admin_id),
                    platform_engine=engines.platform,
                    journals_engine=engines.journals,
                    analytics_engine=engines.analytics,
                    bus_url=bus_url,
                )
            )
            _log.info("TelegramBotWinglet started (admin_user_id=%s)", admin_id)
        except (ValueError, RuntimeError) as e:
            _log.error("TelegramBotWinglet failed to start: %s — continuing without it", e)
    else:
        _log.info("Telegram disabled: set DESK_TELEGRAM_TOKEN + DESK_TELEGRAM_ADMIN_ID to enable")

    # Everything this entry point starts is up: a supervisor that waited on
    # `system.status` may now treat the brain as ready.
    if brain.runtime is not None:
        brain.runtime.mark_boot_complete()

    return server, started


async def _shutdown(server: BusServer, started: list[BaseWinglet], engines: ProdEngines) -> None:
    """Stop winglets in reverse boot order, then bus, then dispose engines."""
    _log.info("stopping %d winglets...", len(started))
    for wg in reversed(started):
        with contextlib.suppress(Exception):
            await wg.stop()
    await server.stop()
    engines.dispose_all()
    _log.info("bye")


async def main() -> None:
    cfg = _read_config()
    _setup_logging(cfg["log_dir"])
    _log.info("desk_run starting")
    _log.info("  DB root:  %s", cfg["db_root"])
    _log.info("  Bus URL:  ws://%s:%d", cfg["bus_host"], cfg["bus_port"])
    _log.info("  Log dir:  %s", cfg["log_dir"])
    _log.info("  Crisis:   %s", cfg["crisis_lock_path"])

    # Created before boot so the runtime-control winglet can bind it: a
    # `system.shutdown` command on the bus then takes the normal shutdown path.
    stop_event = asyncio.Event()
    cfg["shutdown_event"] = stop_event

    engines = make_prod_engines(cfg["db_root"])
    warn_if_stale_root(cfg["db_root"])

    # First-run: make the bundled strategies visible in the cockpit (idempotent).
    try:
        paper_account = ensure_paper_account(engines.platform)
        registered = ensure_registered(engines.platform)
        _log.info(
            "  Strategies: %d bundled templates registered (paper account: %s)",
            len(registered),
            paper_account,
        )
    except Exception as exc:  # noqa: BLE001 — never block the brain on this
        _log.warning("bundled strategy registration failed: %s", exc)

    server, started = await _boot(cfg, engines)
    _log.info("READY — %d winglets online. Ctrl-C to stop.", len(started))

    def _on_signal() -> None:
        _log.info("shutdown signal received")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        # Windows asyncio doesn't support signal.SIGTERM via add_signal_handler.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _on_signal)

    try:
        await stop_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        await _shutdown(server, started, engines)


if __name__ == "__main__":
    # Argparse for --help affordance, but config is env-driven by design
    # (matches how Windows services / systemd pass config).
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
