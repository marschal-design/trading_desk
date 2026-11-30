// Analytics tab — per-instance + per-strategy scorecard, live-vs-research reference.
//
// Guiding principle (Stijn, 2026-06-05): the system DESCRIBES, it does not PRESCRIBE.
// No approve/reject verdict — descriptive status only (on track / below standard /
// not feasible right now / low sample). The HUMAN decides success/failure. See
// desk/ANALYTICS_TAB.md.
//
// Read side: analytics.request.{instance_stats (paper+demo+live), strategies_list,
//   instances_list, accounts_list, equity_curve (per demo account)}.

import { useEffect, useMemo, useState } from "react";
import { busCall, busSubscribe, onBusEvent } from "../ipc/client";
import { useBusStore } from "../store/busStore";
import { EquityCurveChart, EquityPoint } from "../components/EquityCurveChart";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { Card, CardBody, CardHeader } from "../ui/Card";
import { PageHeader } from "../ui/PageHeader";
import { Stat, StatRow } from "../ui/Stat";
import { Table } from "../ui/Table";
import styles from "./AnalyticsPage.module.css";

// ---- Tunable, descriptive-only thresholds (Stijn tunes; NEVER a pass/fail gate) ----
// Below MIN_SAMPLE trades we say nothing — two trades is not winning or failing.
const MIN_SAMPLE = 5;
// "on track" = live avg-R is within this fraction of the research per-trade avg-R.
const ON_TRACK_FRACTION = 0.7;
// R/month needs a meaningful elapsed window or it's noise — show "building" below this.
const MIN_MONTHS_FOR_RPM = 0.5;
const MS_PER_MONTH = 1000 * 60 * 60 * 24 * 30.44;

interface InstanceStatRow {
  instance_id: string;
  strategy_id: string;
  account_id: string;
  account_type: string;
  trade_count: number;
  wins: number;
  losses: number;
  win_rate: number; // 0..1
  avg_r: number;
  cum_r: number;
  best_r: number;
  worst_r: number;
  max_drawdown_r: number;
  total_pnl_usd: number;
  normalized_pnl_usd: number;
  first_trade_time: string | null;
  last_trade_time: string | null;
}

interface AccountHealth {
  equity: number;
  balance: number;
  dd_today_pct: number;
  dd_total_pct: number;
  peak_equity_all_time: number;
  open_positions_count: number;
}

interface ComplianceCaps {
  daily_dd_threshold_pct: number;
  total_dd_threshold_pct: number;
  total_dd_anchor: string;
  risk_base_usd: number;
}

interface Baseline {
  baseline_per_mo_pct?: number;
  baseline_total_r?: number;
  baseline_win_rate_pct?: number;
  baseline_n_trades?: number;
  baseline_variant?: string;
  research_path?: string;
  method?: string;
}

interface StrategyRow {
  strategy_id: string;
  name: string;
  baseline: Baseline;
}

interface AccountRow {
  account_id: string;
  account_type: string;
  initial_balance_usd: number | null;
}

interface InstanceRow {
  instance_id: string;
  strategy_id: string;
  account_id: string;
  status: string;
}

type Tone = "ontrack" | "below" | "notfeasible" | "lowsample" | "none";

interface Status {
  label: string;
  tone: Tone;
}

interface CorrRow {
  instance_a: string;
  instance_b: string;
  corr: number;
  tier: string; // low | med | high
  n_overlap: number;
}

interface TradeRow {
  trade_id: string;
  instance_id: string;
  account_id: string;
  instrument: string;
  direction: string;
  entry_time: string | null;
  entry_price: number | null;
  exit_time: string | null;
  exit_price: number | null;
  exit_reason: string | null;
  r_multiple: number | null;
  pnl_usd: number | null;
  status: string;
}

const REFRESH_TOPICS = [
  "strategy.trade_closed.**",
  "strategy.spawn_completed.**",
  "strategy.state.**",
];

function fmtDateTime(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  const p = (n: number) => n.toString().padStart(2, "0");
  return `${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())} ${p(d.getUTCHours())}:${p(d.getUTCMinutes())}`;
}

function researchAvgR(b: Baseline): number | null {
  if (b.baseline_total_r != null && b.baseline_n_trades) {
    return b.baseline_total_r / b.baseline_n_trades;
  }
  return null;
}

// Descriptive status — NOT a verdict. Low-sample overrides everything.
function statusFor(row: InstanceStatRow, baseline: Baseline | undefined): Status {
  if (row.trade_count < MIN_SAMPLE) return { label: "low sample", tone: "lowsample" };
  const ravg = baseline ? researchAvgR(baseline) : null;
  if (ravg == null) return { label: "no reference", tone: "none" };
  if (row.avg_r <= 0) return { label: "not feasible right now", tone: "notfeasible" };
  if (row.avg_r >= ON_TRACK_FRACTION * ravg) return { label: "on track", tone: "ontrack" };
  return { label: "below standard", tone: "below" };
}

// R/month "since first trade" against the live clock. Null until the window is
// meaningful (avoids a 1-day-old instance reading +90R/month).
function rPerMonth(firstTrade: string | null, cumR: number): { rpm: number | null; days: number } {
  if (!firstTrade) return { rpm: null, days: 0 };
  const elapsedMs = Date.now() - new Date(firstTrade).getTime();
  const months = elapsedMs / MS_PER_MONTH;
  const days = Math.max(0, Math.floor(elapsedMs / (1000 * 60 * 60 * 24)));
  if (months < MIN_MONTHS_FOR_RPM) return { rpm: null, days };
  return { rpm: cumR / months, days };
}

function fmtR(r: number): string {
  return `${r >= 0 ? "+" : ""}${r.toFixed(2)}R`;
}

// Total-DD floor = the equity level that busts the account = anchor × (1 − total_DD%).
// Uses the account's configured initial_balance as anchor (compliance anchor =
// "initial_balance"), falling back to the fixed risk base. Null if no caps known.
function ddFloor(initial: number | null, caps: ComplianceCaps | null): number | null {
  if (caps == null) return null;
  const base = initial ?? caps.risk_base_usd;
  return base * (1 - caps.total_dd_threshold_pct / 100);
}

function fmtUsd(n: number): string {
  const s = Math.abs(n) >= 1000 ? Math.round(n).toLocaleString("en-US") : Math.round(n).toString();
  return `${n < 0 ? "-" : ""}$${s.replace("-", "")}`;
}

interface Rollup {
  strategy_id: string;
  trade_count: number;
  wins: number;
  cum_r: number;
  earliestFirst: string | null;
}

function rollup(rows: InstanceStatRow[], strategyId: string): Rollup {
  const mine = rows.filter((r) => r.strategy_id === strategyId);
  let trade_count = 0;
  let wins = 0;
  let cum_r = 0;
  let earliestFirst: string | null = null;
  for (const r of mine) {
    trade_count += r.trade_count;
    wins += r.wins;
    cum_r += r.cum_r;
    if (r.first_trade_time && (!earliestFirst || r.first_trade_time < earliestFirst)) {
      earliestFirst = r.first_trade_time;
    }
  }
  return { strategy_id: strategyId, trade_count, wins, cum_r, earliestFirst };
}

export function AnalyticsPage(): JSX.Element {
  const [paperStats, setPaperStats] = useState<InstanceStatRow[]>([]);
  const [demoStats, setDemoStats] = useState<InstanceStatRow[]>([]);
  const [liveStats, setLiveStats] = useState<InstanceStatRow[]>([]);
  const [strategies, setStrategies] = useState<StrategyRow[]>([]);
  const [accounts, setAccounts] = useState<AccountRow[]>([]);
  const [instances, setInstances] = useState<InstanceRow[]>([]);
  const [equityByAccount, setEquityByAccount] = useState<Record<string, EquityPoint[]>>({});
  const [healthByAccount, setHealthByAccount] = useState<Record<string, AccountHealth | null>>({});
  const [caps, setCaps] = useState<ComplianceCaps | null>(null);
  const [viewMode, setViewMode] = useState<"labels" | "numbers">("labels");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // D: trade-history view (persisted journals via trades_for_account).
  const [historyAccount, setHistoryAccount] = useState("");
  const [trades, setTrades] = useState<TradeRow[]>([]);
  // E: pairwise return-correlation tiers (paper + demo merged).
  const [correlations, setCorrelations] = useState<CorrRow[]>([]);
  const reconnectEpoch = useBusStore((s) => s.reconnectEpoch);

  const baselineBy = useMemo(() => {
    const m: Record<string, Baseline> = {};
    for (const s of strategies) m[s.strategy_id] = s.baseline ?? {};
    return m;
  }, [strategies]);

  const acctTypeBy = useMemo(() => {
    const m: Record<string, string> = {};
    for (const a of accounts) m[a.account_id] = a.account_type;
    return m;
  }, [accounts]);

  async function refresh(): Promise<void> {
    setLoading(true);
    setError(null);
    try {
      const [
        paperResp,
        demoResp,
        liveResp,
        stratResp,
        instResp,
        accResp,
        capsResp,
        corrPaper,
        corrDemo,
        corrLive,
      ] = await Promise.all([
        busCall("analytics.request.instance_stats", {
          account_type: "paper",
        }),
        busCall("analytics.request.instance_stats", {
          account_type: "demo",
        }),
        busCall("analytics.request.instance_stats", {
          account_type: "live",
        }),
        busCall("analytics.request.strategies_list"),
        busCall("analytics.request.instances_list"),
        busCall("analytics.request.accounts_list"),
        busCall("analytics.request.compliance_caps"),
        busCall("analytics.request.instance_correlations", { account_type: "paper" }),
        busCall("analytics.request.instance_correlations", { account_type: "demo" }),
        busCall("analytics.request.instance_correlations", { account_type: "live" }),
      ]);
      if (paperResp.ok) setPaperStats(paperResp.result as InstanceStatRow[]);
      if (demoResp.ok) setDemoStats(demoResp.result as InstanceStatRow[]);
      if (liveResp.ok) setLiveStats(liveResp.result as InstanceStatRow[]);
      {
        const merged: CorrRow[] = [];
        if (corrPaper.ok) merged.push(...(corrPaper.result as CorrRow[]));
        if (corrDemo.ok) merged.push(...(corrDemo.result as CorrRow[]));
        if (corrLive.ok) merged.push(...(corrLive.result as CorrRow[]));
        merged.sort((a, b) => Math.abs(b.corr) - Math.abs(a.corr));
        setCorrelations(merged);
      }
      if (stratResp.ok) setStrategies(stratResp.result as StrategyRow[]);
      if (instResp.ok) setInstances(instResp.result as InstanceRow[]);
      if (capsResp.ok) setCaps(capsResp.result as ComplianceCaps | null);
      if (accResp.ok) {
        const accs = accResp.result as AccountRow[];
        setAccounts(accs);
        // Equity curves + health: demo accounts only (paper is statistics-only, no balance).
        const demoAccts = accs.filter((a) => a.account_type === "demo");
        const [curves, healths] = await Promise.all([
          Promise.all(
            demoAccts.map((a) =>
              busCall("analytics.request.equity_curve", {
                account_id: a.account_id,
              })
            )
          ),
          Promise.all(
            demoAccts.map((a) =>
              busCall("analytics.request.account_health", {
                account_id: a.account_id,
              })
            )
          ),
        ]);
        const byAcct: Record<string, EquityPoint[]> = {};
        const healthAcct: Record<string, AccountHealth | null> = {};
        demoAccts.forEach((a, i) => {
          const c = curves[i];
          if (c.ok) byAcct[a.account_id] = c.result as EquityPoint[];
          const h = healths[i];
          if (h.ok) healthAcct[a.account_id] = h.result as AccountHealth | null;
        });
        setEquityByAccount(byAcct);
        setHealthByAccount(healthAcct);
      }
      const firstErr =
        (!paperResp.ok && paperResp.error?.message) ||
        (!demoResp.ok && demoResp.error?.message) ||
        (!liveResp.ok && liveResp.error?.message) ||
        (!stratResp.ok && stratResp.error?.message);
      if (firstErr) setError(firstErr);
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void refresh();
    REFRESH_TOPICS.forEach((p) => void busSubscribe(p));
    const unsub = onBusEvent(({ topic }) => {
      if (REFRESH_TOPICS.some((p) => topic.startsWith(p.replace(".**", "")))) void refresh();
    });
    return () => unsub();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (reconnectEpoch > 0) void refresh();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reconnectEpoch]);

  async function fetchTrades(accountId: string): Promise<void> {
    if (!accountId) return;
    const r = await busCall("analytics.request.trades_for_account",
      { account_id: accountId, limit: 100 }
    );
    if (r.ok) setTrades(r.result as TradeRow[]);
  }

  // Default the history account once accounts load (prefer a demo = real fills).
  useEffect(() => {
    if (!historyAccount && accounts.length) {
      const demo = accounts.find((a) => a.account_type === "demo");
      setHistoryAccount((demo ?? accounts[0]).account_id);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [accounts]);

  // Portfolio-level summary: the one line an operator reads before the detail.
  const totals = useMemo(() => {
    const all = [...paperStats, ...demoStats];
    const trades = all.reduce((s, r) => s + r.trade_count, 0);
    const wins = all.reduce((s, r) => s + r.wins, 0);
    const cumR = all.reduce((s, r) => s + r.cum_r, 0);
    const red = all.filter((r) => r.trade_count >= MIN_SAMPLE && r.cum_r < 0).length;
    return {
      trades,
      cumR,
      winRate: trades > 0 ? (wins / trades) * 100 : 0,
      red,
      instances: all.length,
    };
  }, [paperStats, demoStats]);

  // (Re)load trades when the selected account changes or the bus reconnects.
  useEffect(() => {
    void fetchTrades(historyAccount);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [historyAccount, reconnectEpoch]);

  // Idle instances (spawned but no closed trades) for one account_type — shown as
  // low-sample so an attached-but-silent variant is visible, not invisible.
  function idleFor(accountType: string, stats: InstanceStatRow[]): InstanceRow[] {
    const traded = new Set(stats.map((s) => s.instance_id));
    return instances.filter(
      (i) => acctTypeBy[i.account_id] === accountType && !traded.has(i.instance_id)
    );
  }

  return (
    <div className={styles.wrap}>
      <PageHeader
        title="Analytics"
        description="How the deployed instances actually perform, with the research reference next to them."
        actions={
          <>
            <div className={styles.segmented} role="group" aria-label="View mode">
              <button
                type="button"
                className={viewMode === "labels" ? `${styles.segment} ${styles.segmentActive}` : styles.segment}
                aria-pressed={viewMode === "labels"}
                onClick={() => setViewMode("labels")}
                data-testid="view-labels"
              >
                Status labels
              </button>
              <button
                type="button"
                className={viewMode === "numbers" ? `${styles.segment} ${styles.segmentActive}` : styles.segment}
                aria-pressed={viewMode === "numbers"}
                onClick={() => setViewMode("numbers")}
                data-testid="view-numbers"
              >
                Raw numbers
              </button>
            </div>
            <Button onClick={() => void refresh()} busy={loading} data-testid="refresh-btn">
              Refresh
            </Button>
          </>
        }
      />

      <Card>
        <CardBody>
          <StatRow>
            <Stat
              label="Trades"
              value={totals.trades}
              hint={`${totals.instances} paper/demo instance${totals.instances === 1 ? "" : "s"} with data`}
            />
            <Stat
              label="Cumulative"
              value={fmtR(totals.cumR)}
              trend={totals.cumR > 0 ? "up" : totals.cumR < 0 ? "down" : null}
              hint="All instances, R"
            />
            <Stat
              label="Win rate"
              value={totals.trades > 0 ? `${totals.winRate.toFixed(0)}%` : "—"}
              hint="Across closed trades"
            />
            <Stat
              label="In the red"
              value={totals.red}
              tone={totals.red > 0 ? "danger" : "neutral"}
              hint={`of ${totals.instances} judged instances`}
            />
          </StatRow>
        </CardBody>
      </Card>

      <p className={styles.principle} data-testid="principle-note">
        This tab <strong>describes</strong> — it does not decide. The research baseline is a
        reference, not a gate. <strong>You</strong> judge whether a strategy is successful or
        failing. Below {MIN_SAMPLE} trades nothing is concluded (low sample).
      </p>

      {error && (
        <div className={styles.error} role="alert" data-testid="analytics-error">
          <span>{error}</span>
          <Button variant="ghost" size="sm" onClick={() => setError(null)}>
            Dismiss
          </Button>
        </div>
      )}

      <Card flush>
        <CardHeader
          title="Paper — statistics only"
          subtitle="No real fills: this is the edge the strategy would have had, not money made."
          meta={<Badge>{paperStats.length}</Badge>}
        />
        <Table dense label="Paper instance scorecard">
          <ScorecardHead viewMode={viewMode} />
          <Scorecard
            testid="paper"
            stats={paperStats}
            idle={idleFor("paper", paperStats)}
            baselineBy={baselineBy}
            strategies={strategies}
            viewMode={viewMode}
            emptyMessage={
              strategies.length > 0
                ? `No paper instance has closed a trade yet. ${strategies.length} strategy template${
                    strategies.length === 1 ? " is" : "s are"
                  } registered — spawn one on the paper account in Strategies, and this table fills after its first closed trade.`
                : "No paper instances and no strategy templates. Import a template folder on the Strategies page first."
            }
          />
        </Table>
      </Card>

      <Card flush>
        <CardHeader
          title="Demo — real broker fills"
          subtitle="Slippage, spread and rejections included, because the broker produced these fills."
          meta={<Badge>{demoStats.length}</Badge>}
        />
        <Table dense label="Demo instance scorecard">
          <ScorecardHead viewMode={viewMode} />
          <Scorecard
            testid="demo"
            stats={demoStats}
            idle={idleFor("demo", demoStats)}
            baselineBy={baselineBy}
            strategies={strategies}
            viewMode={viewMode}
            emptyMessage={
              accounts.some((a) => a.account_type === "demo")
                ? "A demo account is connected, but nothing is spawned on it yet. Spawn an instance against it in Strategies."
                : "No demo account yet. Add one in Accounts (with its terminal), then spawn an instance against it in Strategies."
            }
          />
        </Table>
      </Card>

      <Card flush>
        <CardHeader
          title="Live — real money"
          subtitle="Actual fills on a funded account. Nothing here is normalized into a promise."
          meta={
            <Badge tone={liveStats.length > 0 ? "danger" : "neutral"}>
              {liveStats.length > 0 ? `${liveStats.length} trading` : "none"}
            </Badge>
          }
        />
        <Table dense label="Live instance scorecard">
          <ScorecardHead viewMode={viewMode} />
          <Scorecard
            testid="live"
            stats={liveStats}
            idle={idleFor("live", liveStats)}
            baselineBy={baselineBy}
            strategies={strategies}
            viewMode={viewMode}
            emptyMessage={
              accounts.some((a) => a.account_type === "live")
                ? "Your live account is connected but has no closed trades yet. Live rows appear only after a real fill is journaled."
                : "Live is opt-in. Attach a live account in Accounts, then spawn an instance on it in Strategies — that is when rows appear here."
            }
          />
        </Table>
      </Card>

      <Card flush>
        <CardHeader
          title="Correlation"
          subtitle="High correlation means the same edge twice, not diversification."
        />
        <div data-testid="correlations">
          {correlations.length === 0 ? (
            <p className={styles.empty} data-testid="corr-empty">
              Not enough overlapping trading days yet to measure correlation.
            </p>
          ) : (
            <table className={styles.table}>
              <thead>
                <tr>
                  <th>Pair</th>
                  <th title="Pearson on overlapping daily-R. + = same edge, − = hedge">Corr</th>
                  <th>Tier</th>
                  <th title="Overlapping trading days the correlation is measured over">Days</th>
                </tr>
              </thead>
              <tbody>
                {correlations.map((c) => (
                  <tr
                    key={`${c.instance_a}|${c.instance_b}`}
                    className={styles.instanceRow}
                    data-testid={`corr-${c.instance_a}|${c.instance_b}`}
                  >
                    <td className={styles.instanceId}>
                      {shortInstance(c.instance_a)} ↔ {shortInstance(c.instance_b)}
                    </td>
                    <td className={c.corr >= 0 ? styles.pos : styles.neg}>{c.corr.toFixed(2)}</td>
                    <td>
                      <span className={`${styles.chip} ${styles[`corr_${c.tier}`]}`}>{c.tier}</span>
                    </td>
                    <td className={styles.muted}>{c.n_overlap}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </Card>

      <Card flush>
        <CardHeader
          title="Equity curves — demo accounts"
          subtitle="Balance history with the daily-DD and total-DD thresholds drawn in."
        />
        {accounts.filter((a) => a.account_type === "demo").length === 0 ? (
          <p className={styles.empty}>No demo accounts.</p>
        ) : (
          accounts
            .filter((a) => a.account_type === "demo")
            .map((a) => {
              const h = healthByAccount[a.account_id];
              const floor = ddFloor(a.initial_balance_usd, caps);
              return (
                <div key={a.account_id} className={styles.equityBlock}>
                  <div className={styles.equityHeader}>
                    <span className={styles.equityLabel}>{a.account_id}</span>
                    {h ? (
                      <span className={styles.healthStats} data-testid={`health-${a.account_id}`}>
                        <span>equity {fmtUsd(h.equity)}</span>
                        <span
                          className={styles.ddPill}
                          title={caps ? `daily budget ${caps.daily_dd_threshold_pct}%` : undefined}
                        >
                          daily DD {h.dd_today_pct.toFixed(2)}%
                          {caps ? ` / ${caps.daily_dd_threshold_pct}%` : ""}
                        </span>
                        <span
                          className={styles.ddPill}
                          title={caps ? `total floor ${fmtUsd(floor ?? 0)}` : undefined}
                        >
                          total DD {h.dd_total_pct.toFixed(2)}%
                          {caps ? ` / ${caps.total_dd_threshold_pct}%` : ""}
                        </span>
                        {floor != null && <span className={styles.muted}>floor {fmtUsd(floor)}</span>}
                      </span>
                    ) : (
                      <span className={styles.muted}>no snapshot yet</span>
                    )}
                  </div>
                  <EquityCurveChart points={equityByAccount[a.account_id] ?? []} floor={floor} />
                </div>
              );
            })
        )}
      </Card>

      <Card flush>
        <CardHeader
          title="Trade history"
          subtitle="Every closed trade for the selected account, newest first."
          actions={
            <label className={styles.historySelect}>
              account
              <select
                value={historyAccount}
                onChange={(e) => setHistoryAccount(e.target.value)}
                data-testid="history-account"
              >
                {accounts.map((a) => (
                  <option key={a.account_id} value={a.account_id}>
                    {a.account_id} ({a.account_type})
                  </option>
                ))}
              </select>
            </label>
          }
        />
        {trades.length === 0 ? (
          <p className={styles.empty} data-testid="history-empty">No trades for this account yet.</p>
        ) : (
          <table className={styles.table} data-testid="history-table">
            <thead>
              <tr>
                <th>Entry</th>
                <th>Instrument</th>
                <th>Dir</th>
                <th>Entry→Exit</th>
                <th>R</th>
                <th>P&amp;L</th>
                <th>Exit</th>
                <th>Status</th>
              </tr>
            </thead>
            <tbody>
              {trades.map((t) => (
                <tr key={t.trade_id} className={styles.instanceRow} data-testid={`trade-${t.trade_id}`}>
                  <td>{fmtDateTime(t.entry_time)}</td>
                  <td>{t.instrument}</td>
                  <td>{(t.direction || "").toUpperCase()}</td>
                  <td className={styles.muted}>
                    {t.entry_price ?? "—"} → {t.exit_price ?? "—"}
                  </td>
                  <td className={(t.r_multiple ?? 0) >= 0 ? styles.pos : styles.neg}>
                    {typeof t.r_multiple === "number" ? fmtR(t.r_multiple) : "—"}
                  </td>
                  <td>{typeof t.pnl_usd === "number" ? fmtUsd(t.pnl_usd) : "—"}</td>
                  <td className={styles.muted}>{t.exit_reason ?? "—"}</td>
                  <td className={styles.status}>{t.status}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
    </div>
  );
}

interface ScorecardProps {
  testid: string;
  stats: InstanceStatRow[];
  idle: InstanceRow[];
  baselineBy: Record<string, Baseline>;
  strategies: StrategyRow[];
  viewMode: "labels" | "numbers";
  /** Shown instead of "No instances yet." — say what the operator's next step is. */
  emptyMessage?: string;
}

/** Shared column header for both scorecards; the body differs, the columns do not. */
function ScorecardHead({ viewMode }: { viewMode: "labels" | "numbers" }): JSX.Element {
  return (
    <thead>
      <tr>
        <th>Instance / strategy</th>
        <th>Trades</th>
        <th>Win%</th>
        <th>Avg R</th>
        <th>Cum R</th>
        <th title="R/month since first trade (live clock)">R/mo</th>
        <th title="Best / worst single-trade R — the shape, not just the average">Best / worst</th>
        <th title="Max drawdown: largest peak-to-trough decline of cumulative R">Max DD</th>
        <th>P&amp;L</th>
        <th>{viewMode === "labels" ? "Status" : "vs reference"}</th>
      </tr>
    </thead>
  );
}

function Scorecard({
  testid,
  stats,
  idle,
  baselineBy,
  strategies,
  viewMode,
  emptyMessage = "No instances yet.",
}: ScorecardProps): JSX.Element {
  // Strategy_ids present either via traded stats or idle (spawned) instances.
  const strategyIds = useMemo(() => {
    const s = new Set<string>();
    stats.forEach((r) => s.add(r.strategy_id));
    idle.forEach((r) => s.add(r.strategy_id));
    return Array.from(s).sort();
  }, [stats, idle]);

  const nameBy = useMemo(() => {
    const m: Record<string, string> = {};
    for (const st of strategies) m[st.strategy_id] = st.name;
    return m;
  }, [strategies]);

  if (strategyIds.length === 0) {
    return (
      <tbody data-testid={`scorecard-${testid}`}>
        <tr>
          <td className={styles.empty} colSpan={10}>
            {emptyMessage}
          </td>
        </tr>
      </tbody>
    );
  }

  return (
    <tbody data-testid={`scorecard-${testid}`}>
      {strategyIds.map((sid) => {
        const b = baselineBy[sid];
        const ru = rollup(stats, sid);
        const instRows = stats.filter((r) => r.strategy_id === sid);
        const idleRows = idle.filter((r) => r.strategy_id === sid);
        const ruRpm = rPerMonth(ru.earliestFirst, ru.cum_r);
        return (
          <FragmentRows
            key={sid}
            sid={sid}
            name={nameBy[sid] ?? sid}
            baseline={b}
            rollup={ru}
            rollupRpm={ruRpm.rpm}
            instRows={instRows}
            idleRows={idleRows}
            viewMode={viewMode}
          />
        );
      })}
    </tbody>
  );
}

interface FragmentRowsProps {
  sid: string;
  name: string;
  baseline: Baseline | undefined;
  rollup: Rollup;
  rollupRpm: number | null;
  instRows: InstanceStatRow[];
  idleRows: InstanceRow[];
  viewMode: "labels" | "numbers";
}

function FragmentRows({
  sid,
  name,
  baseline,
  rollup: ru,
  rollupRpm,
  instRows,
  idleRows,
  viewMode,
}: FragmentRowsProps): JSX.Element {
  const ruWinRate = ru.trade_count > 0 ? ru.wins / ru.trade_count : 0;
  const refStr = baseline
    ? `ref: ${baseline.baseline_variant ?? "?"} · ${
        baseline.baseline_per_mo_pct ?? "?"
      }%/mo · ${baseline.baseline_win_rate_pct ?? "?"}% WR · ${
        baseline.baseline_total_r ?? "?"
      }R/${baseline.baseline_n_trades ?? "?"}t`
    : "ref: —";

  return (
    <>
      <tr className={styles.strategyRow} data-testid={`strat-${sid}`}>
        <td className={styles.strategyName}>
          {name}
          <span className={styles.ref}>{refStr}</span>
        </td>
        <td>{ru.trade_count}</td>
        <td>{ru.trade_count > 0 ? `${(ruWinRate * 100).toFixed(0)}%` : "—"}</td>
        <td>—</td>
        <td className={ru.cum_r >= 0 ? styles.pos : styles.neg}>{fmtR(ru.cum_r)}</td>
        <td>{rollupRpm != null ? fmtR(rollupRpm) : "—"}</td>
        <td>—</td>
        <td>—</td>
        <td>—</td>
        <td className={styles.rollupTag}>rollup</td>
      </tr>
      {instRows.map((row) => {
        const st = statusFor(row, baseline);
        const rpm = rPerMonth(row.first_trade_time, row.cum_r);
        const ravg = baseline ? researchAvgR(baseline) : null;
        return (
          <tr key={row.instance_id} className={styles.instanceRow} data-testid={`inst-${row.instance_id}`}>
            <td className={styles.instanceId}>{shortInstance(row.instance_id)}</td>
            <td>{row.trade_count}</td>
            <td>{(row.win_rate * 100).toFixed(0)}%</td>
            <td>{fmtR(row.avg_r)}</td>
            <td className={row.cum_r >= 0 ? styles.pos : styles.neg}>{fmtR(row.cum_r)}</td>
            <td>
              {rpm.rpm != null ? (
                fmtR(rpm.rpm)
              ) : (
                <span className={styles.muted} title={`${rpm.days}d elapsed`}>
                  building
                </span>
              )}
            </td>
            <td className={styles.muted}>
              {fmtR(row.best_r)} / {fmtR(row.worst_r)}
            </td>
            <td className={styles.neg} title="largest peak-to-trough decline in cumulative R">
              {row.max_drawdown_r > 0 ? `-${row.max_drawdown_r.toFixed(2)}R` : "0.00R"}
            </td>
            <td>{fmtUsd(row.normalized_pnl_usd)}</td>
            <td>
              {viewMode === "labels" ? (
                <span
                  className={`${styles.chip} ${styles[`chip_${st.tone}`]}`}
                  data-testid={`status-${row.instance_id}`}
                >
                  {st.label}
                </span>
              ) : (
                <span className={styles.muted} data-testid={`delta-${row.instance_id}`}>
                  {ravg != null
                    ? `avg ${fmtR(row.avg_r)} vs ${fmtR(ravg)}`
                    : "no ref"}
                </span>
              )}
            </td>
          </tr>
        );
      })}
      {idleRows.map((row) => (
        <tr key={row.instance_id} className={styles.instanceRow} data-testid={`idle-${row.instance_id}`}>
          <td className={styles.instanceId}>{shortInstance(row.instance_id)}</td>
          <td>0</td>
          <td>—</td>
          <td>—</td>
          <td>—</td>
          <td>—</td>
          <td>—</td>
          <td>—</td>
          <td>—</td>
          <td>
            <span className={`${styles.chip} ${styles.chip_lowsample}`}>
              {viewMode === "labels" ? "low sample" : "0 trades"}
            </span>
          </td>
        </tr>
      ))}
    </>
  );
}

// "v2-btc.18011.demo5.V11" → "demo5 · V11" (account · run_tag), full id on hover.
function shortInstance(iid: string): JSX.Element {
  const parts = iid.split(".");
  const acct = parts.length >= 3 ? parts[2] : iid;
  const tag = parts.length >= 4 ? parts.slice(3).join(".") : "";
  return (
    <span title={iid}>
      {acct}
      {tag ? ` · ${tag}` : ""}
    </span>
  );
}
