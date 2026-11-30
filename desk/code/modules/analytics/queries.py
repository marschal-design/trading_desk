"""Analytics query helpers — read-only metric computations from DB rows.

Equity curve: pulled from `account_state_snapshots` (per-account time series).
Daily P&L: pulled from `daily_account_summary`.
Instance performance: aggregated from `journals.trades` per instance.

These helpers do NO write side effects. They're pure read pipelines that
the UI / claude-cli-admin call when surfacing metrics.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date as date_cls
from datetime import datetime

from sqlalchemy import desc, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from db.models import AccountStateSnapshot, DailyAccountSummary, Trade


@dataclass(frozen=True)
class EquityPoint:
    ts_utc: datetime
    equity: float
    balance: float
    floating_pnl_usd: float
    dd_today_pct: float


@dataclass(frozen=True)
class DailyPnLRow:
    date: date_cls
    opening_balance: float
    closing_balance: float
    realized_pnl_usd: float
    trades_count: int
    max_drawdown_today_pct: float


@dataclass(frozen=True)
class AccountHealth:
    """Latest known financial state for one account — the risk/health cockpit
    (10.F) snapshot. Read from the most recent account_state_snapshots row."""

    account_id: str
    ts_utc: datetime
    balance: float
    equity: float
    floating_pnl_usd: float
    dd_today_pct: float
    dd_total_pct: float
    peak_equity_all_time: float
    open_positions_count: int


@dataclass(frozen=True)
class InstancePerformance:
    """Trade-level metrics aggregated for one strategy instance."""

    instance_id: str
    trades_count: int
    wins: int
    losses: int
    win_rate: float  # 0.0–1.0
    avg_r: float
    total_pnl_usd: float
    total_costs_usd: float
    best_r: float
    worst_r: float


@dataclass(frozen=True)
class InstanceStat:
    """One row of the Analytics-tab scorecard — per-instance aggregate over
    Trades of ONE account_type. R-multiple based (account-size invariant) so it
    compares directly to research baselines. `first_trade_time` lets the UI
    compute R/month "since first trade" with the live clock (keeps this query
    deterministic + testable). account_id/strategy_id are parsed from the
    instance_id (`<strategy_id>.<magic>.<account_id>.<run_tag>`)."""

    instance_id: str
    strategy_id: str
    account_id: str
    account_type: str
    trade_count: int
    wins: int
    losses: int
    win_rate: float  # 0.0–1.0
    avg_r: float
    cum_r: float
    best_r: float
    worst_r: float
    max_drawdown_r: float  # largest peak-to-trough decline of cumulative R (≥ 0)
    total_pnl_usd: float
    first_trade_time: datetime | None
    last_trade_time: datetime | None


def equity_curve(
    engine: Engine,
    *,
    account_id: str,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = 5000,
) -> list[EquityPoint]:
    """Time-ordered equity points for one account. Reads
    `analytics.account_state_snapshots`. Caller bounds the window via
    start/end to keep result size sane (default cap 5000 points).
    """
    stmt = select(AccountStateSnapshot).where(AccountStateSnapshot.account_id == account_id)
    if start is not None:
        stmt = stmt.where(AccountStateSnapshot.ts_utc >= start)
    if end is not None:
        stmt = stmt.where(AccountStateSnapshot.ts_utc <= end)
    # Take the NEWEST `limit` points (descending + LIMIT), then hand them back in
    # time order. Ordering ascending before the LIMIT returned the oldest slice and
    # hid the recent period the cockpit actually shows (audit M1).
    stmt = stmt.order_by(AccountStateSnapshot.ts_utc.desc()).limit(max(1, int(limit)))
    with Session(engine) as session:
        rows = list(session.execute(stmt).scalars().all())
    rows.reverse()
    return [
        EquityPoint(
            ts_utc=r.ts_utc,
            equity=r.equity,
            balance=r.balance,
            floating_pnl_usd=r.floating_pnl_usd,
            dd_today_pct=r.dd_today_pct,
        )
        for r in rows
    ]


def daily_pnl(
    engine: Engine,
    *,
    account_id: str,
    start_date: date_cls | None = None,
    end_date: date_cls | None = None,
) -> list[DailyPnLRow]:
    """Daily P&L rollup rows for one account."""
    stmt = select(DailyAccountSummary).where(DailyAccountSummary.account_id == account_id)
    if start_date is not None:
        stmt = stmt.where(DailyAccountSummary.date >= start_date)
    if end_date is not None:
        stmt = stmt.where(DailyAccountSummary.date <= end_date)
    stmt = stmt.order_by(DailyAccountSummary.date)
    with Session(engine) as session:
        rows = session.execute(stmt).scalars().all()
    return [
        DailyPnLRow(
            date=r.date,
            opening_balance=r.opening_balance,
            closing_balance=r.closing_balance,
            realized_pnl_usd=r.realized_pnl_usd,
            trades_count=r.trades_count,
            max_drawdown_today_pct=r.max_drawdown_today_pct,
        )
        for r in rows
    ]


def account_health(engine: Engine, *, account_id: str) -> AccountHealth | None:
    """Latest persisted snapshot for one account, or None if no rows exist yet.
    Reads `analytics.account_state_snapshots` (the rows AccountStateWriter persists).
    """
    stmt = (
        select(AccountStateSnapshot)
        .where(AccountStateSnapshot.account_id == account_id)
        .order_by(desc(AccountStateSnapshot.ts_utc))
        .limit(1)
    )
    with Session(engine) as session:
        row = session.execute(stmt).scalar_one_or_none()
    if row is None:
        return None
    return AccountHealth(
        account_id=row.account_id,
        ts_utc=row.ts_utc,
        balance=row.balance,
        equity=row.equity,
        floating_pnl_usd=row.floating_pnl_usd,
        dd_today_pct=row.dd_today_pct,
        dd_total_pct=row.dd_total_pct,
        peak_equity_all_time=row.peak_equity_all_time,
        open_positions_count=row.open_positions_count,
    )


def open_risk_usd(engine: Engine, *, account_id: str) -> float:
    """Sum of locked-at-entry risk across OPEN trades on one account — the live
    open-risk the operator (and the 10.D pre-trade gate) cares about. Reads
    `journals.trades`; `engine` MUST be the journals engine.
    """
    with Session(engine) as session:
        rows = (
            session.execute(
                select(Trade.risk_at_entry_usd).where(
                    Trade.account_id == account_id,
                    Trade.status == "open",
                )
            )
            .scalars()
            .all()
        )
    return float(sum(r or 0.0 for r in rows))


def instance_performance(engine: Engine, *, instance_id: str) -> InstancePerformance:
    """Aggregate closed trades for one instance. Open trades excluded
    (no R yet). Returns zeroed result if no closed trades exist.
    """
    with Session(engine) as session:
        rows = (
            session.execute(
                select(Trade).where(
                    Trade.instance_id == instance_id,
                    Trade.status == "closed",
                )
            )
            .scalars()
            .all()
        )

    if not rows:
        return InstancePerformance(
            instance_id=instance_id,
            trades_count=0,
            wins=0,
            losses=0,
            win_rate=0.0,
            avg_r=0.0,
            total_pnl_usd=0.0,
            total_costs_usd=0.0,
            best_r=0.0,
            worst_r=0.0,
        )

    rs = [t.r_multiple for t in rows if t.r_multiple is not None]
    pnls = [t.pnl_usd or 0.0 for t in rows]
    costs = [t.costs_usd or 0.0 for t in rows]
    wins = sum(1 for r in rs if r > 0)
    # Break-even (r == 0) is neither a win nor a loss (audit L9).
    losses = sum(1 for r in rs if r < 0)
    decided = wins + losses

    return InstancePerformance(
        instance_id=instance_id,
        trades_count=len(rows),
        wins=wins,
        losses=losses,
        win_rate=wins / decided if decided else 0.0,
        avg_r=sum(rs) / len(rs) if rs else 0.0,
        total_pnl_usd=sum(pnls),
        total_costs_usd=sum(costs),
        best_r=max(rs) if rs else 0.0,
        worst_r=min(rs) if rs else 0.0,
    )


@dataclass(frozen=True)
class InstanceCorrelation:
    """Pairwise return-correlation between two instances over overlapping trading days.
    `corr` is Pearson on the per-day summed-R series; `tier` buckets |corr| for the
    'stacked same edge vs diversified' read. Only pairs with >= min_overlap common days
    are returned (low-overlap = not enough to say — honesty, like the scorecard's low-N)."""

    instance_a: str
    instance_b: str
    corr: float
    tier: str  # low | med | high
    n_overlap: int


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx == 0 or vy == 0:
        return None  # a flat series has no variance → correlation undefined
    return cov / (vx**0.5 * vy**0.5)


def instance_correlations(
    engine: Engine,
    *,
    account_type: str = "paper",
    min_overlap: int = 10,
) -> list[InstanceCorrelation]:
    """Pairwise daily-R correlation across instances of ONE account_type (V1 E / #11).

    Builds each instance's per-UTC-day summed-R series from CLOSED trades (R realized at
    exit), then Pearson on the overlapping days for every pair. Tier on |corr|: HIGH >0.6
    (stacked same edge — not diversification), MED 0.3-0.6, LOW <0.3. Pairs below
    `min_overlap` common days are omitted (not enough data to judge). `engine` = journals.
    Returned sorted by |corr| desc so the most-correlated pairs surface first.
    """
    with Session(engine) as session:
        rows = (
            session.execute(
                select(Trade).where(Trade.account_type == account_type, Trade.status == "closed")
            )
            .scalars()
            .all()
        )

    by_inst: dict[str, dict[date_cls, float]] = {}
    for t in rows:
        if t.r_multiple is None:
            continue
        when = t.exit_time or t.entry_time
        if when is None:
            continue
        series = by_inst.setdefault(t.instance_id, {})
        d = when.date()
        series[d] = series.get(d, 0.0) + t.r_multiple

    insts = sorted(by_inst)
    out: list[InstanceCorrelation] = []
    for i in range(len(insts)):
        for j in range(i + 1, len(insts)):
            a, b = insts[i], insts[j]
            common = sorted(set(by_inst[a]) & set(by_inst[b]))
            if len(common) < min_overlap:
                continue
            r = _pearson([by_inst[a][d] for d in common], [by_inst[b][d] for d in common])
            if r is None:
                continue
            tier = "high" if abs(r) > 0.6 else ("med" if abs(r) >= 0.3 else "low")
            out.append(InstanceCorrelation(a, b, r, tier, len(common)))
    out.sort(key=lambda c: abs(c.corr), reverse=True)
    return out


def instance_stats(
    engine: Engine,
    *,
    account_type: str = "paper",
    include_open: bool = False,
) -> list[InstanceStat]:
    """Per-instance aggregates over Trades of ONE account_type — the Analytics
    scorecard data. One row per instance_id that has ≥1 matching trade, sorted by
    instance_id. Closed-only by default (open trades have no R yet).

    `engine` MUST be the journals engine. The UI groups rows by strategy_id for
    the per-strategy rollup, and derives R/month from `first_trade_time`.
    """
    with Session(engine) as session:
        stmt = select(Trade).where(Trade.account_type == account_type)
        if not include_open:
            stmt = stmt.where(Trade.status == "closed")
        rows = session.execute(stmt).scalars().all()

    buckets: dict[str, list[Trade]] = {}
    for t in rows:
        buckets.setdefault(t.instance_id, []).append(t)

    out: list[InstanceStat] = []
    for iid in sorted(buckets):
        trades = buckets[iid]
        parts = iid.split(".")
        # instance_id = "<strategy_id>.<magic>.<account_id>.<run_tag>"
        sid = parts[0] if parts else "unknown"
        acct = parts[2] if len(parts) >= 3 else ""
        rs = [t.r_multiple for t in trades if t.r_multiple is not None]
        wins = sum(1 for r in rs if r > 0)
        losses = sum(1 for r in rs if r < 0)  # break-even is neither (audit L9)
        decided = wins + losses
        cum_r = sum(rs) if rs else 0.0
        # Max drawdown in R = largest peak-to-trough decline of the cumulative-R
        # curve, in chronological order. 0.0 if monotonically up (or no trades).
        ordered = sorted(trades, key=lambda t: (t.entry_time is None, t.entry_time))
        running = 0.0
        peak = 0.0
        max_dd = 0.0
        for t in ordered:
            if t.r_multiple is None:
                continue
            running += t.r_multiple
            peak = max(peak, running)
            max_dd = max(max_dd, peak - running)
        pnls = [t.pnl_usd or 0.0 for t in trades]
        entries = [t.entry_time for t in trades if t.entry_time]
        exits = [t.exit_time for t in trades if t.exit_time]
        first = min(entries) if entries else None
        last = max(exits) if exits else (max(entries) if entries else None)
        out.append(
            InstanceStat(
                instance_id=iid,
                strategy_id=sid,
                account_id=acct,
                account_type=account_type,
                trade_count=len(trades),
                wins=wins,
                losses=losses,
                win_rate=wins / decided if decided else 0.0,
                avg_r=cum_r / len(rs) if rs else 0.0,
                cum_r=cum_r,
                best_r=max(rs) if rs else 0.0,
                worst_r=min(rs) if rs else 0.0,
                max_drawdown_r=max_dd,
                total_pnl_usd=sum(pnls),
                first_trade_time=first,
                last_trade_time=last,
            )
        )
    return out
