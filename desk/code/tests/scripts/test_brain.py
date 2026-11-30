"""build_full_brain — composition + order + toggle contract (Operator Brain S1).

The conductor must compose the SAME shared winglet set + boot order for every caller, so
the soak can no longer silently run a minimal brain (no kill-switch / no DD alerts). These
tests pin: the always-on safety/observation winglets are present; the boot order honors the
constraints (Crisis before the orchestrator; PaperTrader before the orchestrator under A10);
the gate + paper + quote toggles behave; and the direct-ref wiring (gate -> orchestrator,
risk-governor -> orchestrator) is in place.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from db.models import Account, Instance, Strategy, Trade
from modules.account_state import AccountStateWriter
from modules.analytics.winglet import AnalyticsWinglet
from modules.broker_bridge import AlertMonitorWinglet, JournalWriter
from modules.crisis_module.winglet import CrisisModuleWinglet
from modules.deployment import load_manifest
from modules.logging_module.winglet import LoggingModuleWinglet
from modules.news_importer.winglet import NewsImporterWinglet
from modules.notification_module.winglet import NotificationModuleWinglet
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from modules.prop_demo_manager.rules import ComplianceRules
from modules.prop_demo_manager.winglet import PropDemoManagerWinglet
from modules.quote_importer import QuoteImporterWinglet
from modules.risk import InstrumentSpecProvider, RiskGovernor
from modules.strategy_harness.winglet import OrchestratorWinglet
from scripts.brain import (
    BrainCoherenceError,
    BrainConfig,
    BrainHandle,
    _reconcile_boot_snapshot,
    assert_feed_covers_instances,
    build_full_brain,
    derive_feed_subscriptions,
)
from tests.helpers.db import make_prod_engines

REPO_ROOT = Path(__file__).resolve().parents[4]
DESK_ROOT = REPO_ROOT / "desk"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"
CRYPTO_RULES_PATH = DESK_ROOT / "compliance" / "crypto_rules.json"
# The example manifest ships in every checkout (the operator's real ones do not), so the
# feed-contract tests build their own deployment instead of reading a private file.
EXAMPLE_MANIFEST_PATH = DESK_ROOT / "deployment" / "manifest.example.json"


def _write_manifest(tmp_path: Path, instances: list[dict], *, templates: dict) -> Path:
    """A minimal valid deployment manifest, written as a fixture."""
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "templates": templates,
                "accounts": [
                    {
                        "account_id": "sample_demo",
                        "broker": "sample",
                        "account_type": "demo",
                        "daily_dd_budget_pct": 5.0,
                        "initial_balance_usd": 100000,
                    }
                ],
                "instances": instances,
            }
        ),
        encoding="utf-8",
    )
    return path


def _config(tmp_path: Path, **overrides) -> BrainConfig:
    base = dict(
        rules=ComplianceRules.load(CRYPTO_RULES_PATH),
        cost_model=load_default_costs(DEFAULT_COSTS_PATH),
        instance_root=tmp_path / "instances",
        crisis_lock_path=tmp_path / "crisis.lock",
    )
    base.update(overrides)
    return BrainConfig(**base)


async def _boot(tmp_path: Path, port: int, config: BrainConfig) -> tuple[BrainHandle, object]:
    engines = make_prod_engines(tmp_path)
    handle = await build_full_brain(engines, bus_host="127.0.0.1", bus_port=port, config=config)
    return handle, engines


async def _teardown(handle: BrainHandle, engines) -> None:  # noqa: ANN001
    import contextlib

    for wg in reversed(handle.started):
        with contextlib.suppress(Exception):
            await wg.stop()
    await handle.server.stop()
    engines.dispose_all()


def _types(handle: BrainHandle) -> list[type]:
    return [type(w) for w in handle.started]


@pytest.mark.asyncio
async def test_demo_soak_composition_has_safety_and_observation_winglets(tmp_path: Path) -> None:
    """Soak-like (no paper): the full shared composition — incl. the winglets the soak
    historically lacked (Logging/Notification/Crisis/AlertMonitor/News)."""
    handle, engines = await _boot(
        tmp_path,
        28850,
        _config(
            tmp_path,
            risk_governor=RiskGovernor(InstrumentSpecProvider()),
            orchestrator_heartbeat_s=999.0,
            include_paper=False,
            include_quote=False,
            include_news=True,
        ),
    )
    try:
        types = _types(handle)
        for required in (
            LoggingModuleWinglet,
            NotificationModuleWinglet,
            CrisisModuleWinglet,
            PropDemoManagerWinglet,
            OrchestratorWinglet,
            JournalWriter,
            AccountStateWriter,
            AlertMonitorWinglet,
            AnalyticsWinglet,
            NewsImporterWinglet,
        ):
            assert required in types, f"missing {required.__name__}"
        # demo soak: no paper attachment
        assert PaperTraderWinglet not in types
        assert QuoteImporterWinglet not in types
        # gate on → prop_manager wired
        assert handle.prop_manager is not None
        # no execution_accounts → no demo subprocess supervisor (paper/soak default)
        assert handle.supervisor is None
        # default: news-restriction NOT enforced → hollow None checker (unchanged behavior)
        assert handle.prop_manager.restriction_checker is None
        # direct-ref wiring: orchestrator got the gate + risk-governor
        sc = handle.orchestrator.spawn_config
        assert sc.prop_demo_manager is handle.prop_manager
        assert sc.risk_governor is not None
    finally:
        await _teardown(handle, engines)


@pytest.mark.asyncio
async def test_boot_order_constraints(tmp_path: Path) -> None:
    """Crisis before the orchestrator; PaperTrader before the orchestrator (A10);
    gate before the orchestrator."""
    handle, engines = await _boot(
        tmp_path,
        28851,
        _config(tmp_path, include_paper=True, include_quote=True, include_news=False),
    )
    try:
        types = _types(handle)
        i_orch = types.index(OrchestratorWinglet)
        assert types.index(CrisisModuleWinglet) < i_orch
        assert types.index(PaperTraderWinglet) < i_orch
        assert types.index(QuoteImporterWinglet) < i_orch
        assert types.index(PropDemoManagerWinglet) < i_orch
        # paper present, news off
        assert NewsImporterWinglet not in types
    finally:
        await _teardown(handle, engines)


def test_derive_feed_subscriptions_unions_template_instruments_and_timeframes(
    tmp_path: Path,
) -> None:
    """The feed CONTRACT = union of (instrument, timeframe) every instance's template
    declares: v2-btc (BTCUSD M15/H1/D1) + v17 (SOL M5/H1/H4)."""
    m = load_manifest(
        _write_manifest(
            tmp_path,
            instances=[
                {"strategy_id": "v2-btc-simpel", "account_id": "sample_demo", "run_tag": "a"},
                {
                    "strategy_id": "v17-sol-liquidity-sweep-reversion",
                    "account_id": "sample_demo",
                    "run_tag": "b",
                },
            ],
            templates={
                "v2-btc-simpel": "desk/strategies/v2-btc-simpel",
                "v17-sol-liquidity-sweep-reversion": "desk/strategies/v17-sol-liquidity-sweep-reversion",
            },
        ),
        repo_root=REPO_ROOT,
    )
    subs = derive_feed_subscriptions(m, REPO_ROOT)
    for pair in (
        ("BTCUSD", "M15"),
        ("BTCUSD", "H1"),
        ("BTCUSD", "D1"),
        ("SOLUSD", "M5"),
        ("SOLUSD", "H4"),
    ):
        assert pair in subs, f"missing {pair}"
    # SOL is not traded on D1 → it must NOT be in the feed contract.
    assert ("SOLUSD", "D1") not in subs


def test_assert_feed_covers_instances_passes_when_complete(tmp_path: Path) -> None:
    m = load_manifest(
        _write_manifest(
            tmp_path,
            instances=[
                {"strategy_id": "v2-btc-simpel", "account_id": "sample_demo", "run_tag": "a"}
            ],
            templates={"v2-btc-simpel": "desk/strategies/v2-btc-simpel"},
        ),
        repo_root=REPO_ROOT,
    )
    full = derive_feed_subscriptions(m, REPO_ROOT)
    assert_feed_covers_instances(m, REPO_ROOT, full)  # no raise


def test_assert_feed_covers_instances_fails_closed_on_missing_instrument(
    tmp_path: Path,
) -> None:
    """Dropping the instrument from the feed must fail-closed (those instances starve)."""
    m = load_manifest(
        _write_manifest(
            tmp_path,
            instances=[
                {"strategy_id": "v2-btc-simpel", "account_id": "sample_demo", "run_tag": "a"}
            ],
            templates={"v2-btc-simpel": "desk/strategies/v2-btc-simpel"},
        ),
        repo_root=REPO_ROOT,
    )
    partial = [(i, tf) for (i, tf) in derive_feed_subscriptions(m, REPO_ROOT) if i != "BTCUSD"]
    with pytest.raises(BrainCoherenceError, match="BTCUSD"):
        assert_feed_covers_instances(m, REPO_ROOT, partial)


def test_assert_feed_covers_instances_fails_closed_on_missing_timeframe(
    tmp_path: Path,
) -> None:
    """Dropping BTCUSD M15 (the primary TF) must fail-closed too."""
    m = load_manifest(
        _write_manifest(
            tmp_path,
            instances=[
                {"strategy_id": "v2-btc-simpel", "account_id": "sample_demo", "run_tag": "a"}
            ],
            templates={"v2-btc-simpel": "desk/strategies/v2-btc-simpel"},
        ),
        repo_root=REPO_ROOT,
    )
    partial = [
        (i, tf)
        for (i, tf) in derive_feed_subscriptions(m, REPO_ROOT)
        if not (i == "BTCUSD" and tf == "M15")
    ]
    with pytest.raises(BrainCoherenceError):
        assert_feed_covers_instances(m, REPO_ROOT, partial)


def test_example_manifest_mixes_paper_and_demo() -> None:
    """The shipped example declares MIXED account types — paper + demo in one brain.
    That drives include_paper (PaperTrader) AND execution_accounts (demo subprocesses) on
    the same brain. The derived feed must still be self-covering."""
    m = load_manifest(EXAMPLE_MANIFEST_PATH, repo_root=REPO_ROOT)
    paper = [a.account_id for a in m.accounts if a.account_type == "paper"]
    demo = [a.account_id for a in m.accounts if a.account_type in ("demo", "live")]
    assert paper, "the example manifest must declare a paper account"
    assert demo, "the example manifest must declare a demo/live account"
    assert_feed_covers_instances(m, REPO_ROOT, derive_feed_subscriptions(m, REPO_ROOT))


@pytest.mark.asyncio
async def test_enforce_news_restriction_wires_a_real_checker(tmp_path: Path) -> None:
    """S4: enforce_news_restriction=True → the gate gets a REAL RestrictionChecker (the
    news leg can block new orders), not the hollow None shell."""
    handle, engines = await _boot(
        tmp_path,
        28853,
        _config(tmp_path, enforce_news_restriction=True, include_paper=False, include_news=True),
    )
    try:
        assert handle.prop_manager is not None
        assert handle.prop_manager.restriction_checker is not None
    finally:
        await _teardown(handle, engines)


@pytest.mark.asyncio
async def test_gate_disabled_skips_prop_manager(tmp_path: Path) -> None:
    """gate=False → no PropDemoManager, prop_manager None, orchestrator gate-ref None."""
    handle, engines = await _boot(
        tmp_path,
        28852,
        _config(tmp_path, gate=False, include_paper=False, include_news=False),
    )
    try:
        types = _types(handle)
        assert PropDemoManagerWinglet not in types
        assert handle.prop_manager is None
        assert handle.orchestrator.spawn_config.prop_demo_manager is None
    finally:
        await _teardown(handle, engines)


# ---------------------------------------------------------------------------
# V1 A0b — reconcile the broker boot snapshot vs strategy-state (orphan policy).
# ---------------------------------------------------------------------------


def _seed_instance(engines, *, magic: int, account_type: str, open_trade: bool) -> str:
    """Seed Strategy + Account + Instance (+ optional OPEN trade) and return instance_id."""
    iid = "v2-btc-simpel.18001.acc1.run1"
    with Session(engines.platform) as s:
        s.add(
            Strategy(
                strategy_id="v2-btc-simpel",
                name="v2-btc-simpel",
                magic_base=18001,
                template_path="/x",
                template_version="1.0.0",
                interface_version=2,
                status="ready",
                enabled=True,
            )
        )
        s.add(
            Account(
                account_id="acc1",
                broker="ic_markets",
                account_type=account_type,
                status="active",
                daily_dd_budget_pct=5.0,
            )
        )
        s.commit()  # commit FK parents BEFORE the Instance (sqlite FK enforcement is on)
    with Session(engines.platform) as s:
        s.add(
            Instance(
                instance_id=iid,
                strategy_id="v2-btc-simpel",
                account_id="acc1",
                run_tag="run1",
                magic=magic,
                instance_path="/x",
                status="running",
            )
        )
        s.commit()
    if open_trade:
        with Session(engines.journals) as s:
            s.add(
                Trade(
                    trade_id="t1",
                    instance_id=iid,
                    account_id="acc1",
                    account_type=account_type,
                    magic=magic,
                    instrument="BTCUSD",
                    direction="long",
                    entry_time=datetime(2026, 6, 5, 9, tzinfo=UTC),
                    entry_price=67000.0,
                    entry_size_lots=0.1,
                    stop_price=66800.0,
                    target_price=67400.0,
                    risk_at_entry_usd=10.0,
                    target_at_entry_usd=20.0,
                    rr_at_entry=2.0,
                    status="open",
                )
            )
            s.commit()
    else:
        # A *known* journal for this account: one closed trade proves the DB root is
        # the live one, so the orphan policy may act (an empty journal is treated as
        # "unknown root" and downgraded to alarm-only — audit M21).
        with Session(engines.journals) as s:
            s.add(
                Trade(
                    trade_id="t0",
                    instance_id=iid,
                    account_id="acc1",
                    account_type=account_type,
                    magic=magic,
                    instrument="BTCUSD",
                    direction="long",
                    entry_time=datetime(2026, 6, 4, 9, tzinfo=UTC),
                    entry_price=67000.0,
                    entry_size_lots=0.1,
                    stop_price=66800.0,
                    target_price=67400.0,
                    risk_at_entry_usd=10.0,
                    target_at_entry_usd=20.0,
                    rr_at_entry=2.0,
                    status="closed",
                )
            )
            s.commit()
    return iid


def _pos(magic: int, ticket: int = 555) -> dict:
    return {
        "ticket": ticket,
        "magic": magic,
        "instrument": "BTCUSD",
        "side": "long",
        "lots": 0.1,
        "entry_price": 67000.0,
    }


class TestReconcileBootSnapshot:
    def test_known_magic_with_open_trade_is_match(self, tmp_path: Path) -> None:
        engines = make_prod_engines(tmp_path)
        try:
            _seed_instance(engines, magic=18001001, account_type="demo", open_trade=True)
            findings, alerts, closes = _reconcile_boot_snapshot(engines, "acc1", [_pos(18001001)])
            assert [f.kind for f in findings] == ["match"]
            assert alerts == [] and closes == []
        finally:
            engines.dispose_all()

    def test_demo_orphan_known_magic_no_open_trade_alarms_only(self, tmp_path: Path) -> None:
        engines = make_prod_engines(tmp_path)
        try:
            _seed_instance(engines, magic=18001001, account_type="demo", open_trade=False)
            findings, alerts, closes = _reconcile_boot_snapshot(engines, "acc1", [_pos(18001001)])
            assert [f.kind for f in findings] == ["orphan"]
            assert findings[0].action == "alarm_only"
            assert len(alerts) == 1 and alerts[0][1] == "warn"
            assert closes == []  # demo never auto-closes
        finally:
            engines.dispose_all()

    def test_demo_orphan_unknown_magic_alarms_only(self, tmp_path: Path) -> None:
        engines = make_prod_engines(tmp_path)
        try:
            _seed_instance(engines, magic=18001001, account_type="demo", open_trade=True)
            findings, alerts, closes = _reconcile_boot_snapshot(
                engines, "acc1", [_pos(99999999)]
            )  # magic nobody owns
            assert findings[0].kind == "orphan"
            assert len(alerts) == 1 and closes == []
        finally:
            engines.dispose_all()

    def test_live_orphan_collects_close(self, tmp_path: Path) -> None:
        engines = make_prod_engines(tmp_path)
        try:
            _seed_instance(engines, magic=18001001, account_type="live", open_trade=False)
            findings, alerts, closes = _reconcile_boot_snapshot(
                engines, "acc1", [_pos(18001001, ticket=777)]
            )
            assert findings[0].kind == "orphan" and findings[0].action == "closed"
            assert len(alerts) == 1 and alerts[0][1] == "critical"
            assert closes == [(777, "reconcile_orphan_close")]
        finally:
            engines.dispose_all()


@pytest.mark.asyncio
async def test_include_admin_adds_claude_admin_and_watchdog(tmp_path: Path) -> None:
    """G: include_admin=True wires the claude-cli-admin winglet (audit + /ask chat) AND
    the admin-watchdog (role 2). Off by default so tests/desk_run stay lean."""
    from modules.claude_cli_admin import AdminWatchdogWinglet, ClaudeCliAdminWinglet

    handle, engines = await _boot(
        tmp_path,
        28853,
        _config(tmp_path, include_paper=False, include_news=False, include_admin=True),
    )
    try:
        types = _types(handle)
        assert ClaudeCliAdminWinglet in types
        assert AdminWatchdogWinglet in types
    finally:
        await _teardown(handle, engines)


@pytest.mark.asyncio
async def test_admin_off_by_default(tmp_path: Path) -> None:
    from modules.claude_cli_admin import AdminWatchdogWinglet, ClaudeCliAdminWinglet

    handle, engines = await _boot(
        tmp_path,
        28854,
        _config(tmp_path, include_paper=False, include_news=False),
    )
    try:
        types = _types(handle)
        assert ClaudeCliAdminWinglet not in types
        assert AdminWatchdogWinglet not in types
    finally:
        await _teardown(handle, engines)
