"""build_full_brain — the shared FULL-composition brain builder (Operator Brain S1).

ONE authoritative place that owns the winglet set, the boot ORDER, the singletons
(one gate, one JournalWriter, one AccountStateWriter), and the direct-ref wiring
(orchestrator <- prop_demo_manager + risk_governor, NOT via the bus). Both `desk_run`
(paper pilot) and `acceptance_run` (demo soak) delegate here so neither hand-rolls its
own composition or boot order — this is the "conductor" from `desk/OPERATOR_BRAIN.md`.

The soak's `_boot_brain` historically ran a MINIMAL composition (no Logging / Notification
/ Crisis / AlertMonitor / News). Routing it through here makes the soak cockpit-complete
AND closes a real safety gap (it placed demo orders with no kill-switch + no DD alerts).

Scope (S1): the SHARED composition. Execution attachments are still partly caller-owned:
  - PaperTrader (paper) is built HERE when `config.include_paper` because of the A10
    ordering rule (it must start BEFORE the orchestrator so its state-recovery republish
    lands with subscribers ready). It is OFF for the demo-only soak.
  - PaperLifecycle / Telegram / CandleImporter and the demo ExecutionSupervisor are still
    added by the caller AFTER build_full_brain returns (they differ per entry / have no
    pre-orchestrator ordering constraint).
S2 turns execution attachment into a full parameter; S3 adds the `operator` entry.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from modules.deployment.manifest import DeploymentManifest

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.server import BusServer
from db.base import CredentialsBase, create_engine_for_db
from db.engines import ProdEngines
from db.models import Account, Instance, Trade
from modules.account_state import AccountStateWriter
from modules.analytics.winglet import AnalyticsWinglet
from modules.broker_bridge import (
    AlertMonitorWinglet,
    ExecutionSupervisor,
    JournalWriter,
    ReconcileConsumer,
    SubprocessExecutionLauncher,
)
from modules.credential_manager.crisis_gate import CrisisGate
from modules.credential_manager.winglet import CredentialManagerWinglet
from modules.crisis_module.winglet import CrisisModuleWinglet
from modules.logging_module.winglet import LoggingModuleWinglet
from modules.news_importer.event_store import EventStore
from modules.news_importer.restriction_check import DEFAULT_MAX_FEED_AGE, RestrictionChecker
from modules.news_importer.winglet import NewsImporterWinglet
from modules.notification_module.winglet import NotificationModuleWinglet
from modules.paper_trader import CostModel, PaperTraderWinglet
from modules.prop_demo_manager.rules import ComplianceRules
from modules.prop_demo_manager.winglet import PropDemoManagerWinglet
from modules.quote_importer import QuoteImporterWinglet
from modules.risk import RiskGovernor
from modules.runtime_control import RuntimeControlWinglet
from modules.strategy_harness import TemplateLoader
from modules.strategy_harness.winglet import OrchestratorWinglet, SpawnConfig
from modules.symbol_catalog.catalog import SymbolCatalog
from winglets.base import BaseWinglet

_log = logging.getLogger("brain")

# Real credentials DB (DPAPI) — desk/state/dbs/credentials.db, NOT the empty
# operator_dbs artifact created by make_prod_engines (see backup_dbs + setup_credentials).
CREDENTIALS_DB = Path(__file__).resolve().parents[3] / "desk" / "state" / "dbs" / "credentials.db"


@dataclass
class BrainConfig:
    """Everything build_full_brain needs to compose one brain. Both entries (and the
    future `operator`) just hand it a config — composition + order live in one place."""

    # --- required ---
    rules: ComplianceRules
    cost_model: CostModel
    instance_root: Path
    crisis_lock_path: Path

    # --- orchestrator / sizing ---
    template_dirs: dict[str, Path] = field(default_factory=dict)
    # Folder a user imports templates into; None = desk/strategies (the bundled tree).
    templates_root: Path | None = None
    initial_balance: float = 100_000.0
    risk_governor: RiskGovernor | None = None  # None = legacy lots pass-through (paper pilot)
    orchestrator_heartbeat_s: float | None = None  # None = orchestrator default

    # --- SEC1 gate ---
    gate: bool = True
    # News-restriction (S4): when enforce_news_restriction is set, build_full_brain builds a
    # real RestrictionChecker (reads NewsImporter's event store) so the gate BLOCKS new orders
    # in a restricted window. Or inject restriction_checker directly (tests). NOTE: crypto pairs
    # are short-circuited as never-restricted, so this only bites for forex/indices. Closing
    # OPEN trades on news is a separate follow-up (only PaperTrader does it today, not the demo
    # bridge) — see OPERATOR_BRAIN.md S4 follow-up.
    enforce_news_restriction: bool = False
    restriction_checker: object | None = None  # explicit injection (else built when enforced)
    initial_balance_by_account: dict[str, float] = field(default_factory=dict)

    # --- composition toggles (the safety/observation winglets are ALWAYS on) ---
    include_paper: bool = False  # PaperTrader (paper execution attachment, pre-orchestrator)
    include_quote: bool = False  # QuoteImporter (paper handle warming; only PaperTrader consumes)
    include_news: bool = True
    include_admin: bool = False  # claude-cli-admin (G): audit cron + chat gateway (/ask backend)

    # --- execution attachment (S2) — orthogonal to composition. Paper execution is
    #     include_paper (in-process PaperTrader); demo/live execution is a subprocess per
    #     account via the ExecutionSupervisor. BOTH can be on at once (the operator brain). ---
    execution_accounts: list[str] = field(default_factory=list)

    # --- runtime control (fase 5) — the caller's stop event. When set, a
    #     `system.shutdown` command on the bus triggers this instead of a kill. ---
    shutdown_event: asyncio.Event | None = None
    # Gate ticket secret (audit C3). Generated per boot when None; one value must
    # reach the handles, the paper engine and every execution subprocess, or their
    # signals are refused as unverified.
    gate_secret: str | None = None
    # Reported through `system.status` so operator tooling (reboot preflight,
    # diagnostics) always knows which DBs this brain is actually using.
    db_root: Path | None = None


@dataclass
class BrainHandle:
    """What build_full_brain returns; the caller keeps appending its own winglets to
    `started` (reverse-stop), and uses `orchestrator`/`prop_manager` for follow-on wiring."""

    server: BusServer
    started: list[BaseWinglet]
    prop_manager: object | None  # PropDemoManager (gate) or None when gate disabled
    orchestrator: OrchestratorWinglet
    supervisor: ExecutionSupervisor | None = None  # demo/live execution (None = paper-only)
    runtime: RuntimeControlWinglet | None = None  # system.status / system.shutdown
    gate_secret: str | None = None  # HMAC secret handles sign orders with this boot


def _no_shutdown() -> None:
    """Placeholder when the caller gave no stop event: refuse to stop silently."""
    _log.warning("system.shutdown requested but this entry bound no shutdown handler")


async def build_full_brain(
    engines: ProdEngines,
    *,
    bus_host: str,
    bus_port: int,
    config: BrainConfig,
) -> BrainHandle:
    """Start the bus + the full shared winglet composition in the canonical order.
    Returns a BrainHandle; the caller adds execution/feed/telegram winglets after."""
    bus_url = f"ws://{bus_host}:{bus_port}"
    server = BusServer(host=bus_host, port=bus_port)
    await server.start()
    _log.info("BusServer listening on %s", bus_url)

    started: list[BaseWinglet] = []

    # One secret per boot: handles sign every order with it, executors verify with it.
    # Rotating per boot means a ticket from a previous run is worthless.
    gate_secret = config.gate_secret or secrets.token_hex(32)

    async def _start(wg: BaseWinglet) -> None:
        await wg.start()
        started.append(wg)

    # 1. Logging — first, so subsequent winglet boot events are persisted.
    await _start(LoggingModuleWinglet(engine=engines.logs, bus_url=bus_url))
    # 1b. Runtime control — `system.status` / `system.shutdown`. Early, so a supervisor
    #     can ask what is alive while the rest is still booting.
    runtime = RuntimeControlWinglet(
        on_shutdown=config.shutdown_event.set if config.shutdown_event else _no_shutdown,
        bus_url=bus_url,
        db_root=str(config.db_root) if config.db_root else None,
    )
    await _start(runtime)
    runtime.watch(lambda: [(wg.name, wg.state) for wg in started])
    # 2. Notification — fan-out for notify.send (before crisis so kill_all alerts publish).
    await _start(NotificationModuleWinglet(bus_url=bus_url))
    # 3. Crisis — kill_all / clear gateway; up before any trading-side winglet.
    await _start(CrisisModuleWinglet(lock_path=config.crisis_lock_path, bus_url=bus_url))
    # 3b. Credential manager — serves cred.* on the bus (MT5 login/password/server setup).
    CREDENTIALS_DB.parent.mkdir(parents=True, exist_ok=True)
    cred_engine = create_engine_for_db(CREDENTIALS_DB)
    CredentialsBase.metadata.create_all(cred_engine)
    await _start(
        CredentialManagerWinglet(
            engine=cred_engine,
            crisis_gate=CrisisGate(lock_path=config.crisis_lock_path),
            bus_url=bus_url,
        )
    )

    # 4. PaperTrader — paper execution attachment. A10: BEFORE the orchestrator so its
    #    state-recovery republish lands with the subscriber side ready. Off for demo soak.
    if config.include_paper:
        await _start(
            PaperTraderWinglet(
                platform_engine=engines.platform,
                journals_engine=engines.journals,
                cost_model=config.cost_model,
                initial_balance=config.initial_balance,
                bus_url=bus_url,
                gate_secret=gate_secret,
            )
        )
        # 4b. QuoteImporter — synth quotes from candles for paper handle warming. Only the
        #     PaperTrader consumes `quote.**`, so it is meaningless without a paper attachment.
        if config.include_quote:
            await _start(
                QuoteImporterWinglet(
                    analytics_engine=engines.analytics,
                    cost_model=config.cost_model,
                    bus_url=bus_url,
                )
            )

    # 4c. SEC1 gate (PropDemoManager) — the single authoritative gate; wildcard
    #     account.state cache; config-first total-DD anchor via initial_balance_by_account.
    #     S4: wire a real RestrictionChecker (reads the same logs.db EventStore NewsImporter
    #     writes + the analytics SymbolCatalog) so the gate's news leg actually blocks new
    #     orders in a restricted window — not a hollow shell. (crypto short-circuits internally.)
    restriction_checker = config.restriction_checker
    if restriction_checker is None and config.enforce_news_restriction:
        _catalog = SymbolCatalog(engines.analytics)
        _catalog.load()
        restriction_checker = RestrictionChecker(
            event_store=EventStore(engines.logs),
            symbol_catalog=_catalog,
            # A stale/never-fetched calendar must block entries, not allow them.
            max_age=DEFAULT_MAX_FEED_AGE,
        )
        _log.info("news-restriction ENFORCED (RestrictionChecker wired to the gate)")
    prop_manager = None
    if config.gate:
        prop_wg = PropDemoManagerWinglet(
            rules=config.rules,
            restriction_checker=restriction_checker,
            account_ids=None,  # wildcard: cache every account.state.<id>
            bus_url=bus_url,
            initial_balance_by_account=config.initial_balance_by_account,
            # Durability: the gate must see a crisis.lock written by a previous
            # run (or by a mode that only writes the lock) — not just bus events.
            crisis_gate=CrisisGate(lock_path=config.crisis_lock_path),
        )
        await _start(prop_wg)
        prop_manager = prop_wg.manager
        _log.info("PropDemoManagerWinglet started (gate=%s, wildcard cache)", config.rules.name)

    # 5. Orchestrator — direct-ref wiring of the gate + risk-governor (NOT via the bus).
    spawn_cfg = SpawnConfig(
        template_loader=TemplateLoader(),
        template_dirs=config.template_dirs,
        instance_root=config.instance_root,
        platform_engine=engines.platform,
        journals_engine=engines.journals,
        cost_model=config.cost_model,
        initial_balance=config.initial_balance,
        prop_demo_manager=prop_manager,
        risk_governor=config.risk_governor,
        gate_secret=gate_secret,
        # Import folder: the parent of the bundled templates (desk/strategies) unless
        # a deployment pointed the brain at its own template tree.
        templates_root=config.templates_root,
    )
    orch_kwargs: dict = {}
    if config.orchestrator_heartbeat_s is not None:
        orch_kwargs["heartbeat_publish_interval_s"] = config.orchestrator_heartbeat_s
    orchestrator = OrchestratorWinglet(bus_url=bus_url, spawn_config=spawn_cfg, **orch_kwargs)
    await _start(orchestrator)

    # 5b. JournalWriter — single brain-side demo/live Trade+Leg persistence (paper writes
    #     its own in-process; subprocesses never touch the DB).
    await _start(JournalWriter(journals_engine=engines.journals, bus_url=bus_url))
    # 5c. AccountStateWriter — single brain-side account.state.** -> analytics equity curve.
    await _start(AccountStateWriter(analytics_engine=engines.analytics, bus_url=bus_url))
    # 5d. AlertMonitor — DD near/hit -> notify.send (measure + alert, never auto-stop).
    await _start(AlertMonitorWinglet(rules=config.rules, bus_url=bus_url))

    # 6. Analytics — read-only query interface for the UI cockpit + Telegram.
    await _start(
        AnalyticsWinglet(
            analytics_engine=engines.analytics,
            journals_engine=engines.journals,
            platform_engine=engines.platform,
            compliance_rules=config.rules,
            bus_url=bus_url,
        )
    )

    # 7. News — FTMO calendar poller (cockpit calendar + the S4 news-close source).
    if config.include_news:
        await _start(
            NewsImporterWinglet(
                logs_engine=engines.logs,
                analytics_engine=engines.analytics,
                bus_url=bus_url,
            )
        )

    # 7b. Claude-as-admin (G) — audit cron (role 1) + chat gateway (role 4, backs the
    #     Telegram /ask). CLI-only (`claude -p`, no Anthropic API). The runner is
    #     best-effort: if the `claude` CLI isn't on PATH, chat is disabled but the audit
    #     still runs. (Watchdog role 2 is its own winglet — AdminWatchdogWinglet below.)
    if config.include_admin:
        runner = None
        try:
            from modules.claude_cli_admin.cli import ClaudeCliRunner

            runner = ClaudeCliRunner()
        except Exception as e:  # noqa: BLE001 — claude CLI absent → chat disabled, audit runs
            _log.warning("claude CLI unavailable (%s) — /ask chat disabled, audit still runs", e)
        from modules.claude_cli_admin.watchdog import AdminWatchdogWinglet
        from modules.claude_cli_admin.winglet import ClaudeCliAdminWinglet

        await _start(
            ClaudeCliAdminWinglet(
                platform_engine=engines.platform,
                logs_engine=engines.logs,
                analytics_engine=engines.analytics,
                runner=runner,
                crisis_lock_path=config.crisis_lock_path,
                bus_url=bus_url,
            )
        )
        await _start(AdminWatchdogWinglet(bus_url=bus_url))

    # 8. Execution attachment — demo/live (S2). Paper execution is the PaperTrader above
    #    (in-process); demo/live is a subprocess PER account, launched + monitored by the
    #    ExecutionSupervisor. Orthogonal to composition: include_paper and execution_accounts
    #    can BOTH be set, so one brain runs paper + demo together (the operator brain).
    supervisor = None
    if config.execution_accounts:
        supervisor = await _start_demo_execution(
            bus_url, config.execution_accounts, engines, gate_secret=gate_secret
        )

    return BrainHandle(
        server=server,
        started=started,
        prop_manager=prop_manager,
        orchestrator=orchestrator,
        supervisor=supervisor,
        runtime=runtime,
        gate_secret=gate_secret,
    )


def _reconcile_boot_snapshot(
    engines: ProdEngines, account_id: str, positions: list[dict]
) -> tuple[list, list[tuple[str, str]], list[tuple[int, str]]]:
    """Run ReconcileConsumer against ONE boot `broker.positions` snapshot (V1 A0b).

    Pure + sync: builds the lookup maps from the DBs, then lets ReconcileConsumer apply the
    orphan policy (live → close + critical alarm; demo → alarm-only — Stijn 2026-06-01). The
    consumer's close/alert callbacks are SYNC, so they COLLECT intents; the async caller does
    the bus I/O afterwards. Returns (findings, alerts[(msg,severity)], closes[(ticket,reason)])."""
    with Session(engines.platform) as ps:
        magic_to_iid = {
            i.magic: i.instance_id for i in ps.execute(select(Instance)).scalars().all()
        }
        acct = ps.get(Account, account_id)
        account_type = acct.account_type if acct is not None else "demo"
    with Session(engines.journals) as js:
        open_iids = set(
            js.execute(select(Trade.instance_id).where(Trade.status == "open")).scalars().all()
        )
        journal_rows = (
            js.execute(
                select(func.count()).select_from(Trade).where(Trade.account_id == account_id)
            ).scalar()
            or 0
        )

    if journal_rows == 0:
        # An account with a broker position but ZERO journal rows means we are
        # reading the wrong DB root (or the journal write failed). Closing live
        # positions on that basis is the worst possible reaction (audit M21), so
        # downgrade to the alarm-only branch: "unknown" is not "orphan".
        _log.warning(
            "reconcile: no journal rows for %s — treating broker positions as UNKNOWN "
            "(alarm only, nothing will be closed)",
            account_id,
        )
        account_type = "unknown"

    alerts: list[tuple[str, str]] = []
    closes: list[tuple[int, str]] = []
    consumer = ReconcileConsumer(
        owner_lookup=lambda m: magic_to_iid.get(m),
        has_open_position=lambda m: magic_to_iid.get(m) in open_iids,
        account_type_lookup=lambda _a: account_type,
        close_position=lambda _a, ticket, reason: closes.append((ticket, reason)),
        alert=lambda _a, message, severity: alerts.append((message, severity)),
    )
    findings = consumer.reconcile(account_id, positions)
    return findings, alerts, closes


async def _start_demo_execution(
    bus_url: str,
    accounts: list[str],
    engines: ProdEngines,
    *,
    ready_timeout_s: float = 30.0,
    gate_secret: str | None = None,
) -> ExecutionSupervisor:
    """Launch + monitor one execution SUBPROCESS per demo/live account (real MT5) and wait
    for each to publish its boot broker.positions (readiness). The snapshot is published
    ONCE on boot, so we subscribe BEFORE start_all to avoid missing it. Returns the started
    supervisor (the caller stops it). PREREQ for real fills: terminals up + AutoTrading on.

    V1 A0b — on the BOOT snapshot we also RECONCILE: compare the broker's real open positions
    against strategy-state per instance-magic, and act on orphans (demo → alarm-only; live →
    close + critical alert). This is what makes a restart/reboot safe — a position the platform
    doesn't account for never silently lingers."""
    ready: set[str] = set()
    listener = BusClient(name="brain-exec-ready", url=bus_url)
    await listener.connect()

    async def _on_pos(env) -> None:  # noqa: ANN001
        account_id = env.payload.get("account_id")
        ready.add(account_id)
        if env.payload.get("trigger") != "boot":
            return
        positions = env.payload.get("positions", []) or []
        findings, alerts, closes = _reconcile_boot_snapshot(engines, account_id, positions)
        for message, severity in alerts:
            await listener.publish(
                "notify.send",
                {
                    "severity": severity,
                    "title": f"Reconcile — orphan position on {account_id}",
                    "body": message,
                    "source": "reconcile",
                },
            )
        # Live-only close path (demo is alarm-only, so `closes` is empty there). NOTE: after a
        # restart the bridge's in-memory ticket mirror is empty, so closing an orphan by ticket
        # needs the mirror seeded from this snapshot — tracked as an A0b follow-up; harmless on
        # demo where nothing is closed.
        for ticket, reason in closes:
            await listener.publish(
                f"strategy.close_request.{account_id}", {"ticket": ticket, "reason": reason}
            )
        orphans = [f for f in findings if f.kind == "orphan"]
        if orphans:
            _log.warning(
                "reconcile[%s]: %d orphan(s) of %d position(s)",
                account_id,
                len(orphans),
                len(findings),
            )
        elif findings:
            _log.info("reconcile[%s]: %d position(s) all matched", account_id, len(findings))

    await listener.subscribe("broker.positions.**", _on_pos)
    await asyncio.sleep(0.2)
    supervisor = ExecutionSupervisor(
        account_ids=accounts,
        launcher=SubprocessExecutionLauncher(bus_url=bus_url, gate_secret=gate_secret),
    )
    await supervisor.start_all()
    for _ in range(int(ready_timeout_s * 10)):
        if ready >= set(accounts):
            break
        await asyncio.sleep(0.1)
    # Give the reconcile handler a beat to publish any alerts before we close the listener.
    await asyncio.sleep(0.3)
    await listener.close()
    if ready >= set(accounts):
        _log.info("execution processes ready: %s", sorted(ready))
    else:
        _log.warning(
            "execution ready=%s of %s — check terminals are up + AutoTrading on",
            sorted(ready),
            accounts,
        )
    return supervisor


# ---------------------------------------------------------------------------
# Regie: derive the feed from the instances + fail-closed coherence guard
# (OPERATOR_BRAIN.md S1.5 — "derive wiring, don't declare it" + boot-time check).
# ---------------------------------------------------------------------------


class BrainCoherenceError(RuntimeError):
    """Raised at boot when the assembled brain is incoherent — e.g. the candle feed
    does not cover an instance's instrument, so that instance would silently never see a
    candle and never trade. Fail-CLOSED: a loud stop beats a half-running brain."""


def derive_feed_subscriptions(
    manifest: DeploymentManifest, repo_root: Path, loader: TemplateLoader | None = None
) -> list[tuple[str, str]]:
    """The candle-feed CONTRACT: the union of (instrument, timeframe) that every manifest
    instance's template declares it needs (module.json instruments x timeframes). Feed
    exactly this so no instance is silently starved of candles — the conductor DERIVES the
    feed from the instances; it is never hand-maintained."""
    loader = loader or TemplateLoader()
    templates = {sid: loader.load(p) for sid, p in manifest.template_dirs(repo_root).items()}
    subs: set[tuple[str, str]] = set()
    for inst in manifest.instances:
        mj = templates[inst.strategy_id].module_json
        for instrument in mj.instruments:
            for timeframe in mj.timeframes:
                subs.add((instrument, timeframe))
    return sorted(subs)


def assert_feed_covers_instances(
    manifest: DeploymentManifest,
    repo_root: Path,
    feed_subscriptions: list[tuple[str, str]],
    loader: TemplateLoader | None = None,
) -> None:
    """Fail-CLOSED coherence guard: every (instrument, timeframe) any instance needs MUST
    be in the feed, else that instance silently never sees a candle and never trades.
    Raises BrainCoherenceError on any gap."""
    needed = set(derive_feed_subscriptions(manifest, repo_root, loader))
    have = set(feed_subscriptions)
    missing = sorted(needed - have)
    if missing:
        raise BrainCoherenceError(
            f"candle feed does not cover {missing} — instances needing those would be "
            f"starved of candles (silent no-trade). Feed provides {sorted(have)}."
        )
