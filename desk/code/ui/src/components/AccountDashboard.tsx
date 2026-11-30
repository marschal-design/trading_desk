// AccountDashboard — shared by the Demo and Live pages.
//
// Reads:
//   - analytics.request.accounts_list              → account selector (by type)
//   - account.state.<account_id> (busStore)        → live equity / DD / positions
//   - analytics.request.{equity_curve, open_risk}  → curve + live open risk
//   - analytics.request.compliance_caps            → the profile's REAL caps
//   - analytics.request.trades_for_account         → paged trade history
//
// Live mode keeps the "this is real money" banner; everything else is identical,
// on purpose — the operator should read the same screen either way.

import { useEffect, useMemo, useState } from "react";
import { busCall } from "../ipc/client";
import { useBusStore } from "../store/busStore";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { Card, CardBody, CardHeader } from "../ui/Card";
import { EmptyState } from "../ui/EmptyState";
import { Field, Select } from "../ui/Field";
import { PageHeader } from "../ui/PageHeader";
import { Stat, StatRow } from "../ui/Stat";
import { Table, Td, Th } from "../ui/Table";
import { EquityCurveChart, type EquityPoint } from "./EquityCurveChart";
import styles from "./AccountDashboard.module.css";

interface AccountRow {
  account_id: string;
  broker: string;
  account_type: string;
  status: string;
  daily_dd_budget_pct: number;
}

interface TradeRow {
  trade_id: string;
  instance_id: string;
  account_id: string;
  instrument: string;
  direction: string;
  entry_time: string | null;
  entry_price: number;
  entry_size_lots: number;
  risk_at_entry_usd: number;
  rr_at_entry: number;
  pnl_usd: number | null;
  r_multiple: number | null;
  exit_reason: string | null;
  status: string;
}

type ComplianceTone = "ok" | "near" | "locked";

// The active profile's REAL enforced caps (analytics.compliance_caps), so the
// cockpit shows true headroom — not the display budget.
interface ComplianceCaps {
  profile: string;
  daily_dd_threshold_pct: number | null;
  total_dd_threshold_pct: number | null;
  total_dd_anchor: string;
  max_open_risk_pct: number | null;
  risk_base_usd: number;
}

/** Tone of one dimension vs its enforced threshold: breach ≥100%, near ≥80%. */
function dimTone(value: number, threshold: number | null | undefined): ComplianceTone {
  if (threshold == null || threshold <= 0) return "ok";
  if (value >= threshold) return "locked";
  if (value >= 0.8 * threshold) return "near";
  return "ok";
}

function worstTone(tones: ComplianceTone[]): ComplianceTone {
  if (tones.includes("locked")) return "locked";
  if (tones.includes("near")) return "near";
  return "ok";
}

function openRiskBudget(caps: ComplianceCaps | null): number | null {
  if (!caps || caps.max_open_risk_pct == null) return null;
  return (caps.max_open_risk_pct / 100) * caps.risk_base_usd;
}

/** At-a-glance account status across ALL enforced limits (worst dimension wins). */
function computeCompliance(
  snap: { ddTodayPct: number; ddTotalPct: number } | undefined,
  caps: ComplianceCaps | null,
  openRiskUsd: number | null,
  crisisActive: boolean
): { label: string; tone: ComplianceTone } {
  if (crisisActive) return { label: "LOCKED · crisis", tone: "locked" };
  if (!snap) return { label: "—", tone: "ok" };
  const dTone = dimTone(snap.ddTodayPct, caps?.daily_dd_threshold_pct);
  const tTone = dimTone(snap.ddTotalPct, caps?.total_dd_threshold_pct);
  const oTone = openRiskUsd != null ? dimTone(openRiskUsd, openRiskBudget(caps)) : "ok";
  const overall = worstTone([dTone, tTone, oTone]);
  if (overall === "ok") return { label: "OK", tone: "ok" };
  const flagged: string[] = [];
  if (dTone !== "ok") flagged.push("daily-DD");
  if (tTone !== "ok") flagged.push("total-DD");
  if (oTone !== "ok") flagged.push("open-risk");
  const word = overall === "locked" ? "BREACH" : "NEAR";
  return { label: `${word} · ${flagged.join(", ")}`, tone: overall };
}

interface Props {
  accountTypeFilter: "paper" | "demo" | "live";
  mode?: "live";
}

const PAGE_SIZE = 25;

export function AccountDashboard({ accountTypeFilter, mode }: Props): JSX.Element {
  const accountStates = useBusStore((s) => s.accountStates);
  const crisisActive = useBusStore((s) => s.crisisActive);
  // Increments on each (re)connect → query-driven views refetch after a brain
  // restart without a UI restart.
  const reconnectEpoch = useBusStore((s) => s.reconnectEpoch);

  const [accounts, setAccounts] = useState<AccountRow[]>([]);
  const [selectedAccount, setSelectedAccount] = useState<string>("");
  const [trades, setTrades] = useState<TradeRow[]>([]);
  const [equityPoints, setEquityPoints] = useState<EquityPoint[]>([]);
  const [openRiskUsd, setOpenRiskUsd] = useState<number | null>(null);
  const [caps, setCaps] = useState<ComplianceCaps | null>(null);
  const [page, setPage] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Load accounts on mount + when the filter changes.
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const resp = await busCall("analytics.request.accounts_list");
      if (cancelled) return;
      if (resp.ok) {
        const all = resp.result as AccountRow[];
        const filtered = all.filter((a) => a.account_type === accountTypeFilter);
        setAccounts(filtered);
        if (filtered.length > 0 && !selectedAccount) {
          setSelectedAccount(filtered[0].account_id);
        }
      } else {
        setError(resp.error?.message ?? resp.error?.code ?? "accounts_list failed");
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [accountTypeFilter, reconnectEpoch]);

  // Load trades when the account or page changes.
  useEffect(() => {
    if (!selectedAccount) return;
    let cancelled = false;
    setLoading(true);
    void (async () => {
      const resp = await busCall("analytics.request.trades_for_account", {
        account_id: selectedAccount,
        limit: PAGE_SIZE,
        offset: page * PAGE_SIZE,
      });
      if (cancelled) return;
      if (resp.ok) {
        const rows = resp.result as TradeRow[];
        setTrades(rows);
        setHasMore(rows.length === PAGE_SIZE);
        setError(null);
      } else {
        setError(resp.error?.message ?? resp.error?.code ?? "trades query failed");
      }
      setLoading(false);
    })();
    return () => {
      cancelled = true;
    };
  }, [selectedAccount, page, reconnectEpoch]);

  // Reset the page when the account switches.
  useEffect(() => {
    setPage(0);
  }, [selectedAccount]);

  // The active profile's enforced caps (profile-level, static for the session).
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const resp = await busCall("analytics.request.compliance_caps");
      if (!cancelled && resp.ok && resp.result) {
        setCaps(resp.result as ComplianceCaps);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [reconnectEpoch]);

  // Risk cockpit data: equity curve + live open-risk. Fetched on account switch
  // and refreshed every 30s (open-risk changes as trades open/close).
  useEffect(() => {
    if (!selectedAccount) {
      setEquityPoints([]);
      setOpenRiskUsd(null);
      return;
    }
    let cancelled = false;
    const load = async (): Promise<void> => {
      const [eq, or] = await Promise.all([
        busCall("analytics.request.equity_curve", { account_id: selectedAccount, limit: 2000 }),
        busCall("analytics.request.open_risk", { account_id: selectedAccount }),
      ]);
      if (cancelled) return;
      if (eq.ok) setEquityPoints(eq.result as EquityPoint[]);
      if (or.ok) setOpenRiskUsd((or.result as { open_risk_usd: number }).open_risk_usd);
    };
    void load();
    const timer = setInterval(() => void load(), 30_000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [selectedAccount, reconnectEpoch]);

  const liveSnapshot = useMemo(
    () => (selectedAccount ? accountStates[selectedAccount] : undefined),
    [accountStates, selectedAccount]
  );

  const selectedRow = accounts.find((a) => a.account_id === selectedAccount);
  // Real enforced thresholds (caps) take precedence over the display budget.
  const dailyThreshold = caps?.daily_dd_threshold_pct ?? selectedRow?.daily_dd_budget_pct ?? null;
  const totalThreshold = caps?.total_dd_threshold_pct ?? null;
  const orBudget = openRiskBudget(caps);
  const compliance = computeCompliance(liveSnapshot, caps, openRiskUsd, crisisActive);

  const pageClass =
    mode === "live" ? `${styles.page} ${styles.liveWrap}` : styles.page;

  return (
    <div className={pageClass} data-testid="account-dashboard" data-mode={mode ?? "demo"}>
      {mode === "live" && (
        <div className={styles.liveBanner} data-testid="live-banner" role="alert">
          <strong>LIVE MODE</strong> — orders on this screen move real money.
        </div>
      )}

      <PageHeader
        title={mode === "live" ? "Live accounts" : "Demo accounts"}
        description={
          mode === "live"
            ? "Real-money accounts. Risk, drawdown headroom and fills, live from the broker."
            : "Broker demo accounts: real fills, real slippage, no real money."
        }
        actions={
          <Field label="Account">
            {({ id }) => (
              <Select
                id={id}
                value={selectedAccount}
                onChange={(e) => setSelectedAccount(e.target.value)}
                disabled={accounts.length === 0}
                data-testid="account-select"
              >
                {accounts.length === 0 && <option value="">— none —</option>}
                {accounts.map((a) => (
                  <option key={a.account_id} value={a.account_id}>
                    {a.account_id} ({a.broker})
                  </option>
                ))}
              </Select>
            )}
          </Field>
        }
      />

      {error && (
        <div className={styles.alertRow} role="alert" data-testid="dash-error">
          <span>{error}</span>
          <Button variant="ghost" size="sm" onClick={() => setError(null)}>
            Dismiss
          </Button>
        </div>
      )}

      {selectedAccount ? (
        <>
          <Card
            className={
              compliance.tone === "locked"
                ? `${styles.riskCard} ${styles.cardLocked}`
                : compliance.tone === "near"
                  ? `${styles.riskCard} ${styles.cardNear}`
                  : styles.riskCard
            }
            data-testid={`equity-card-${selectedAccount}`}
            data-status={compliance.tone}
          >
            <CardHeader
              title={`Risk & health${caps ? ` · ${caps.profile}` : ""}`}
              meta={
                <Badge
                  tone={
                    compliance.tone === "locked"
                      ? "danger"
                      : compliance.tone === "near"
                        ? "warn"
                        : "ok"
                  }
                  dot
                  data-testid="compliance-badge"
                >
                  {compliance.label}
                </Badge>
              }
              subtitle="Every number is measured against the profile's enforced caps, not a display budget."
            />
            <CardBody>
              {liveSnapshot ? (
                <>
                  <StatRow>
                    <Stat label="Balance" value={fmtDollars(liveSnapshot.balance)} />
                    <Stat label="Equity" value={fmtDollars(liveSnapshot.equity)} />
                    <Stat
                      label="Floating P&L"
                      value={fmtSignedDollars(liveSnapshot.floatingPnlUsd)}
                      trend={
                        liveSnapshot.floatingPnlUsd > 0
                          ? "up"
                          : liveSnapshot.floatingPnlUsd < 0
                            ? "down"
                            : null
                      }
                    />
                    <Stat
                      label="DD today"
                      value={vsThreshold(
                        `${liveSnapshot.ddTodayPct.toFixed(2)}%`,
                        dailyThreshold,
                        "%"
                      )}
                      tone={statTone(dimTone(liveSnapshot.ddTodayPct, dailyThreshold))}
                    />
                    <Stat
                      label="DD total"
                      value={vsThreshold(
                        `${liveSnapshot.ddTotalPct.toFixed(2)}%`,
                        totalThreshold,
                        "%"
                      )}
                      tone={statTone(dimTone(liveSnapshot.ddTotalPct, totalThreshold))}
                    />
                    <Stat
                      label="Open risk"
                      value={
                        openRiskUsd === null
                          ? "—"
                          : orBudget != null
                            ? `${fmtDollars(openRiskUsd)} / ${fmtDollars(orBudget)}`
                            : fmtDollars(openRiskUsd)
                      }
                      tone={
                        openRiskUsd != null ? statTone(dimTone(openRiskUsd, orBudget)) : "neutral"
                      }
                    />
                    <Stat
                      label="Open positions"
                      value={liveSnapshot.openPositionsCount.toString()}
                    />
                    {liveSnapshot.initialBalance > 0 && (
                      <Stat label="DD anchor" value={fmtDollars(liveSnapshot.initialBalance)} />
                    )}
                  </StatRow>
                  <div className={styles.curve}>
                    <EquityCurveChart
                      points={equityPoints}
                      floor={liveSnapshot.initialBalance > 0 ? liveSnapshot.initialBalance : null}
                    />
                  </div>
                </>
              ) : (
                <EmptyState
                  title={`Waiting for account.state.${selectedAccount}…`}
                  description="The brain publishes an account snapshot on every candle and on demand."
                  compact
                />
              )}
            </CardBody>
          </Card>

          <Card flush>
            <CardHeader
              title="Recent trades"
              meta={<Badge>{trades.length}</Badge>}
              subtitle="Newest first, straight from journals."
              actions={
                <div className={styles.pageNav}>
                  <Button
                    size="sm"
                    onClick={() => setPage((p) => Math.max(0, p - 1))}
                    disabled={page === 0 || loading}
                    data-testid="prev-page"
                  >
                    Previous
                  </Button>
                  <span className={styles.pageLabel} data-testid="page-label">
                    page {page + 1}
                  </span>
                  <Button
                    size="sm"
                    onClick={() => setPage((p) => p + 1)}
                    disabled={!hasMore || loading}
                    data-testid="next-page"
                  >
                    Next
                  </Button>
                </div>
              }
            />
            <Table dense label="Recent trades">
              <thead>
                <tr>
                  <Th>Entry</Th>
                  <Th>Instrument</Th>
                  <Th>Dir</Th>
                  <Th align="right">Size</Th>
                  <Th align="right">Risk $</Th>
                  <Th align="right">RR</Th>
                  <Th align="right">P&L</Th>
                  <Th align="right">R</Th>
                  <Th>Status</Th>
                  <Th>Exit reason</Th>
                </tr>
              </thead>
              <tbody>
                {trades.length === 0 ? (
                  <tr>
                    <td className={styles.empty} colSpan={10}>
                      no trades
                    </td>
                  </tr>
                ) : (
                  trades.map((t) => (
                    <tr key={t.trade_id} data-testid={`trade-row-${t.trade_id}`}>
                      <Td className={styles.mono}>{t.entry_time ? fmtTs(t.entry_time) : "—"}</Td>
                      <Td className={styles.mono}>{t.instrument}</Td>
                      <Td className={styles.mono}>{t.direction}</Td>
                      <Td align="right" className={styles.mono}>
                        {t.entry_size_lots}
                      </Td>
                      <Td align="right" className={styles.mono}>
                        {t.risk_at_entry_usd ? `$${t.risk_at_entry_usd.toFixed(0)}` : "—"}
                      </Td>
                      <Td align="right" className={styles.mono}>
                        {t.rr_at_entry ? t.rr_at_entry.toFixed(1) : "—"}
                      </Td>
                      <Td align="right" className={`${styles.mono} ${pnlTone(t.pnl_usd)}`}>
                        {t.pnl_usd === null
                          ? "—"
                          : `${t.pnl_usd >= 0 ? "+" : ""}${t.pnl_usd.toFixed(2)}`}
                      </Td>
                      <Td align="right" className={styles.mono}>
                        {t.r_multiple === null ? "—" : t.r_multiple.toFixed(2)}
                      </Td>
                      <Td className={styles.status}>{t.status}</Td>
                      <Td>{t.exit_reason ?? "—"}</Td>
                    </tr>
                  ))
                )}
              </tbody>
            </Table>
          </Card>
        </>
      ) : (
        <Card>
          <EmptyState
            title={`No ${accountTypeFilter} accounts configured`}
            description={
              mode === "live"
                ? "Live trading needs a broker account with stored credentials. Add one in Accounts."
                : "A demo account is created by the broker bridge when MT5 credentials are configured."
            }
          />
        </Card>
      )}
    </div>
  );
}

function statTone(tone: ComplianceTone): "neutral" | "warn" | "danger" {
  if (tone === "locked") return "danger";
  if (tone === "near") return "warn";
  return "neutral";
}

/** "value / threshold" display, e.g. "2.10% / 4.5%" (— when no threshold). */
function vsThreshold(value: string, threshold: number | null, suffix: string): string {
  return threshold != null ? `${value} / ${threshold.toFixed(1)}${suffix}` : value;
}

function pnlTone(pnl: number | null): string {
  if (pnl === null) return "";
  return pnl >= 0 ? styles.pos : styles.neg;
}

/** Always-positive dollar amount, e.g. balance/equity. */
function fmtDollars(n: number): string {
  return `$${n.toFixed(2)}`;
}

/** Signed dollar amount with the minus BEFORE the dollar sign. */
function fmtSignedDollars(n: number): string {
  if (n >= 0) return `+$${n.toFixed(2)}`;
  return `-$${Math.abs(n).toFixed(2)}`;
}

function fmtTs(iso: string): string {
  const d = new Date(iso);
  const pad = (n: number) => n.toString().padStart(2, "0");
  return (
    `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ` +
    `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`
  );
}
