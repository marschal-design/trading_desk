"""deploy_common — shared deploy/runner helpers (Operator Brain S5).

The small stateless helpers that BOTH the operator brain (`scripts/operator.py`) and the
validation/CI runner (`scripts/acceptance_run.py`) need: register a manifest into platform.db,
publish spawn requests, build a live-bar bus payload, print the per-instance analytics table.

They lived in `acceptance_run` (the CI tool), which made the prod `operator` import from the CI
runner — backwards. Relocated here so both import from a neutral module. Pure helpers: no bus
server, no winglets, no hardcoded ports (`_spawn_instances` takes the bus `url` explicitly).
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from bus.client import BusClient
from db.models import Account, Strategy, Trade
from modules.analytics.queries import instance_performance
from modules.strategy_harness import (
    TemplateLoader,
    compute_instance_id,
    despawn_instance,
    write_overrides,
)

_CODE_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = _CODE_ROOT.parent.parent


def _prep_db(
    manifest, platform_engine, *, instance_root=None, clean: bool = False
) -> list[tuple[str, str, str, str]]:  # noqa: ANN001
    """Register Strategy + Account rows + per-instance overrides. Returns the list of
    (strategy_id, account_id, run_tag, instance_id) to spawn.

    clean=True (real run, persistent DB): despawn any prior instance BEFORE writing its
    overrides — despawn_instance also deletes the override rows, so despawning AFTER would
    wipe the overrides we just wrote (the lots=1.0-instead-of-0.1 bug)."""
    loader = TemplateLoader()
    templates = {sid: loader.load(p) for sid, p in manifest.template_dirs(REPO_ROOT).items()}
    desired: list[tuple[str, str, str, str]] = []
    with Session(platform_engine) as s:
        for sid, loaded in templates.items():
            if s.get(Strategy, sid) is None:
                mj = loaded.module_json
                s.add(
                    Strategy(
                        strategy_id=sid,
                        name=mj.name,
                        magic_base=mj.magic_base,
                        template_path=str(manifest.template_dirs(REPO_ROOT)[sid]),
                        template_version=mj.template_version,
                        interface_version=mj.interface_version,
                        status="ready",
                        enabled=True,
                    )
                )
        for acc in manifest.accounts:
            if s.get(Account, acc.account_id) is None:
                s.add(
                    Account(
                        account_id=acc.account_id,
                        broker=acc.broker,
                        account_type=acc.account_type,
                        status="active",
                        daily_dd_budget_pct=acc.daily_dd_budget_pct,
                        initial_balance_usd=acc.initial_balance_usd,
                    )
                )
        s.commit()
    for inst in manifest.instances:
        loaded = templates[inst.strategy_id]
        iid = compute_instance_id(
            loaded.module_json.name, loaded.module_json.magic_base, inst.account_id, inst.run_tag
        )
        if clean and instance_root is not None:
            # Despawn FIRST (removes folder + Instance + override rows) so the overrides
            # we write next survive to spawn-time.
            with contextlib.suppress(Exception):
                despawn_instance(
                    instance_id=iid, instance_root=instance_root, engine=platform_engine
                )
        if inst.overrides:
            write_overrides(platform_engine, iid, inst.overrides)
        desired.append((inst.strategy_id, inst.account_id, inst.run_tag, iid))
    return desired


async def _spawn_instances(
    pub: BusClient, desired: list, *, url: str, allow_existing: bool = False
) -> int:
    """Publish a spawn_request per instance, wait for spawn_completed. Returns count.
    `url` is the bus the internal listener connects to — passed explicitly by each caller
    (the operator on :7777, the soak on :7799) so this helper is not pinned to one port.

    `allow_existing=True` (PERSISTENT boot): reload each instance in place — keep its
    folder/magic/state.json, only regenerate config.json — and restore state on start.
    This is what lets the operator survive a restart without wiping live trading state.
    `False` (clean/CI run): spawn fresh (errors on a leftover folder)."""
    completed: set[str] = set()
    listener = BusClient(name="deploy-spawn", url=url)
    await listener.connect()

    async def _on_done(env) -> None:  # noqa: ANN001
        completed.add(env.payload.get("instance_id"))

    await listener.subscribe("strategy.spawn_completed.**", _on_done)
    await asyncio.sleep(0.2)
    for sid, acc, run_tag, _iid in desired:
        await pub.publish(
            "strategy.spawn_request",
            {
                "strategy_id": sid,
                "account_id": acc,
                "run_tag": run_tag,
                "auto_start": True,
                "allow_existing": allow_existing,
            },
        )
    for _ in range(120):
        if len(completed) >= len(desired):
            break
        await asyncio.sleep(0.1)
    await listener.close()
    print(f"[spawn] {len(completed)}/{len(desired)} instances spawned + armed")
    await asyncio.sleep(0.5)  # let bridges arm on spawn_completed
    return len(completed)


def _live_bar_payload(bar, instrument: str) -> dict:  # noqa: ANN001
    return {
        "symbol": instrument,
        "timeframe": bar.timeframe.value,
        "open_time_utc": bar.open_time_utc.isoformat(),
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
        "source": "mt5_live",
    }


def _print_table(journals_engine, desired) -> None:  # noqa: ANN001
    """Per-instance breakdown. instance_performance() is CLOSED-only, so we also
    query open-trade counts directly (a trade still open at feed-end isn't a stat yet)."""
    print("\n=== PER-INSTANCE ANALYTICS (demo) ===")
    print(
        f"{'instance':<40} {'open':>5} {'closed':>6} {'wins':>5} {'win%':>6} "
        f"{'avgR':>7} {'cumR':>7} {'pnl$':>9}"
    )
    with Session(journals_engine) as s:
        open_counts = dict(
            s.execute(
                select(Trade.instance_id, func.count())
                .where(Trade.status == "open")
                .group_by(Trade.instance_id)
            ).all()
        )
    tot_open = tot_closed = 0
    for _sid, _acc, _rt, iid in desired:
        p = instance_performance(journals_engine, instance_id=iid)
        nopen = int(open_counts.get(iid, 0))
        cum_r = p.avg_r * p.trades_count
        print(
            f"{iid:<40} {nopen:>5} {p.trades_count:>6} {p.wins:>5} {p.win_rate * 100:>5.0f}% "
            f"{p.avg_r:>7.2f} {cum_r:>7.2f} {p.total_pnl_usd:>9.2f}"
        )
        tot_open += nopen
        tot_closed += p.trades_count
    print(f"{'TOTAL':<40} {tot_open:>5} {tot_closed:>6}")
