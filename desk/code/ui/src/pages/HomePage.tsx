// Overview: the screen an operator leaves open.
//
// Reading order is deliberate — what is the account worth, what is open, what
// needs a decision, what happened. Module health is a collapsed line at the
// bottom: it matters when something is wrong, not when everything is fine.

import { useEffect, useMemo, useState } from "react";
import { busCall, onBusEvent } from "../ipc/client";
import { useBusStore, type OpenPosition } from "../store/busStore";
import { LED, type LedState } from "../components/LED";
import { AlertFeed } from "../components/AlertFeed";
import { KillSwitch } from "../components/KillSwitch";
import { KNOWN_MODULES, positionCommand, resolveModuleName } from "../lib/topics";
import { useAction } from "../lib/useAction";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { Card, CardBody, CardHeader } from "../ui/Card";
import { ConfirmDialog } from "../ui/Dialog";
import { EmptyState } from "../ui/EmptyState";
import { Input } from "../ui/Field";
import { PageHeader } from "../ui/PageHeader";
import { Stat, StatRow } from "../ui/Stat";
import { Table, Td, Th } from "../ui/Table";
import { Tooltip } from "../ui/Tooltip";
import styles from "./HomePage.module.css";

const HEARTBEAT_STALE_MS = 60_000;

interface InstanceRow {
  instance_id: string;
  strategy_id: string;
  account_id: string;
  run_tag: string;
  status: string;
}

interface EquityPoint {
  ts_utc: string;
  equity: number;
}

interface DailyPnlRow {
  date: string;
  realized_pnl_usd: number;
}

interface PnlSummary {
  day: number;
  week: number;
  month: number;
  total: number;
}

function summarizePnl(rows: DailyPnlRow[]): PnlSummary {
  const today = new Date().toISOString().slice(0, 10);
  const sorted = [...rows].sort((a, b) => a.date.localeCompare(b.date));
  const day = sorted.filter((r) => r.date === today).reduce((s, r) => s + r.realized_pnl_usd, 0);
  const week = sorted.slice(-7).reduce((s, r) => s + r.realized_pnl_usd, 0);
  const month = sorted.slice(-30).reduce((s, r) => s + r.realized_pnl_usd, 0);
  const total = sorted.reduce((s, r) => s + r.realized_pnl_usd, 0);
  return { day, week, month, total };
}

function ledState(
  module: { online: boolean; lastHeartbeatTs: number | null } | undefined
): LedState {
  if (!module) return "unknown";
  if (!module.online) return "offline";
  if (module.lastHeartbeatTs && Date.now() - module.lastHeartbeatTs > HEARTBEAT_STALE_MS) {
    return "warn";
  }
  return "online";
}

function money(value: number, signed = false): string {
  const sign = signed ? (value > 0 ? "+" : value < 0 ? "-" : "") : value < 0 ? "-" : "";
  const abs = Math.abs(value).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  return `${sign}$${abs}`;
}

function toneClass(value: number): string {
  if (Math.abs(value) < 0.005) return "num text-secondary";
  return value > 0 ? "num text-ok" : "num text-danger";
}

/** Minimal SVG sparkline for equity values (no recharts dependency). */
function Sparkline({ values, width = 120, height = 26 }: { values: number[]; width?: number; height?: number }): JSX.Element {
  if (values.length < 2) {
    return <span className="text-muted">—</span>;
  }
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const step = width / (values.length - 1);
  const points = values
    .map((v, i) => `${(i * step).toFixed(1)},${(height - ((v - min) / span) * height).toFixed(1)}`)
    .join(" ");
  const color = values[values.length - 1] >= values[0] ? "var(--ok)" : "var(--danger)";
  return (
    <svg width={width} height={height} className={styles.sparkline} aria-hidden="true">
      <polyline points={points} fill="none" stroke={color} strokeWidth="1.5" />
    </svg>
  );
}

type InstanceTab = "instance" | "account" | "group";
type ConfirmKind = { kind: "close" | "partial"; position: OpenPosition } | null;

export function HomePage(): JSX.Element {
  const modules = useBusStore((s) => s.modules);
  const accountStates = useBusStore((s) => s.accountStates);
  const logLines = useBusStore((s) => s.logLines);
  const crisisActive = useBusStore((s) => s.crisisActive);
  const reconnectEpoch = useBusStore((s) => s.reconnectEpoch);

  const [instances, setInstances] = useState<InstanceRow[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const { busy: actionBusy, run: runAction } = useAction();
  const [posDrafts, setPosDrafts] = useState<
    Record<number, { frac: string; sl: string; tp: string }>
  >({});
  const [instancesTab, setInstancesTab] = useState<InstanceTab>("instance");
  const [equityByAccount, setEquityByAccount] = useState<Record<string, EquityPoint[]>>({});
  const [pnlByAccount, setPnlByAccount] = useState<Record<string, PnlSummary>>({});
  const [confirming, setConfirming] = useState<ConfirmKind>(null);

  const accounts = useMemo(() => Object.values(accountStates), [accountStates]);

  const allPositions: OpenPosition[] = useMemo(
    () => accounts.flatMap((a) => a.openPositions ?? []),
    [accounts]
  );

  const totals = useMemo(() => {
    const equity = accounts.reduce((s, a) => s + a.equity, 0);
    const balance = accounts.reduce((s, a) => s + a.balance, 0);
    const floating = accounts.reduce((s, a) => s + a.floatingPnlUsd, 0);
    const dayPnl = Object.values(pnlByAccount).reduce((s, p) => s + p.day, 0);
    const worstDd = accounts.reduce((m, a) => Math.max(m, a.ddTodayPct), 0);
    return { equity, balance, floating, dayPnl, worstDd };
  }, [accounts, pnlByAccount]);

  const modulesOnline = KNOWN_MODULES.filter(
    (name) => modules[resolveModuleName(name, Object.keys(modules)) ?? ""]?.online === true
  ).length;

  async function refreshInstances(): Promise<void> {
    const resp = await busCall("analytics.request.instances_list");
    if (resp.ok) setInstances(resp.result as InstanceRow[]);
  }

  useEffect(() => {
    void refreshInstances();
    const unsub = onBusEvent(({ topic }) => {
      if (
        topic.startsWith("strategy.state.") ||
        topic.startsWith("strategy.spawn_completed.") ||
        topic.startsWith("strategy.spawn_failed.")
      ) {
        void refreshInstances();
      }
    });
    return () => unsub();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reconnectEpoch]);

  // Pull an equity curve + daily P&L per account (sparkline + P&L summary).
  useEffect(() => {
    if (accounts.length === 0) return;
    let cancelled = false;
    void (async () => {
      for (const acct of accounts) {
        const eqResp = await busCall("analytics.request.equity_curve", {
          account_id: acct.accountId,
          limit: 200,
        });
        if (!cancelled && eqResp.ok) {
          const points = eqResp.result as EquityPoint[];
          setEquityByAccount((prev) => ({ ...prev, [acct.accountId]: points }));
        }
        const pnlResp = await busCall("analytics.request.daily_pnl", {
          account_id: acct.accountId,
        });
        if (!cancelled && pnlResp.ok) {
          const rows = pnlResp.result as DailyPnlRow[];
          setPnlByAccount((prev) => ({ ...prev, [acct.accountId]: summarizePnl(rows) }));
        }
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [accounts.map((a) => a.accountId).join(",")]);

  function requestClose(p: OpenPosition): void {
    if (!p.instanceId) {
      setActionMsg(`Cannot close ticket ${p.ticket}: the position carries no instance id`);
      return;
    }
    setConfirming({ kind: "close", position: p });
  }

  async function confirmClose(p: OpenPosition): Promise<void> {
    if (!p.instanceId) return;
    await runAction(
      () =>
        busCall(positionCommand("close", p.instanceId as string), {
          ticket: p.ticket,
          reason: "operator_close",
        }),
      {
        success: `Close queued for ticket ${p.ticket}`,
        successDetail: "Fills at the next bar open (fair-fill symmetry).",
      }
    );
  }

  async function moveToBreakeven(p: OpenPosition): Promise<void> {
    if (!p.instanceId) {
      setActionMsg(`Cannot modify ticket ${p.ticket}: the position carries no instance id`);
      return;
    }
    await runAction(
      () =>
        busCall(positionCommand("modify", p.instanceId as string), {
          ticket: p.ticket,
          breakeven: true,
          reason: "operator_breakeven",
        }),
      {
        success: `Break-even queued for ticket ${p.ticket}`,
        successDetail: "The engine sets the stop to the entry price; it never widens it.",
      }
    );
  }

  function posDraft(p: OpenPosition): { frac: string; sl: string; tp: string } {
    return posDrafts[p.ticket] ?? { frac: "50", sl: "", tp: "" };
  }

  function patchPosDraft(
    p: OpenPosition,
    patch: Partial<{ frac: string; sl: string; tp: string }>
  ): void {
    setPosDrafts({ ...posDrafts, [p.ticket]: { ...posDraft(p), ...patch } });
  }

  function requestPartialClose(p: OpenPosition): void {
    if (!p.instanceId) {
      setActionMsg(`Cannot close ticket ${p.ticket}: the position carries no instance id`);
      return;
    }
    const pct = Number(posDraft(p).frac);
    if (!Number.isFinite(pct) || pct <= 0 || pct >= 100) {
      setActionMsg("Partial close needs a percentage between 1 and 99");
      return;
    }
    setConfirming({ kind: "partial", position: p });
  }

  async function confirmPartialClose(p: OpenPosition): Promise<void> {
    if (!p.instanceId) return;
    const pct = Number(posDraft(p).frac);
    await runAction(
      () =>
        busCall(positionCommand("close", p.instanceId as string), {
          ticket: p.ticket,
          fraction: pct / 100,
          reason: "operator_partial_close",
        }),
      {
        success: `Partial close queued for ticket ${p.ticket}`,
        successDetail: `${pct}% of the position.`,
      }
    );
  }

  async function setLevels(p: OpenPosition): Promise<void> {
    if (!p.instanceId) {
      setActionMsg(`Cannot modify ticket ${p.ticket}: the position carries no instance id`);
      return;
    }
    const draft = posDraft(p);
    const slText = draft.sl.trim();
    const tpText = draft.tp.trim();
    if (slText === "" && tpText === "") {
      setActionMsg("Enter an SL and/or TP before applying");
      return;
    }
    const sl = slText === "" ? null : Number(slText);
    const tp = tpText === "" ? null : Number(tpText);
    const isLong = p.direction === "long";
    if (sl !== null) {
      if (!Number.isFinite(sl) || sl <= 0) {
        setActionMsg("SL must be a positive number");
        return;
      }
      // A stop on the wrong side of the entry closes the position immediately.
      if (isLong ? sl >= p.entryPrice : sl <= p.entryPrice) {
        setActionMsg(
          `SL ${sl} is on the wrong side of the entry (${p.entryPrice}) for a ${p.direction}`
        );
        return;
      }
    }
    if (tp !== null) {
      if (!Number.isFinite(tp) || tp <= 0) {
        setActionMsg("TP must be a positive number");
        return;
      }
      if (isLong ? tp <= p.entryPrice : tp >= p.entryPrice) {
        setActionMsg(
          `TP ${tp} is on the wrong side of the entry (${p.entryPrice}) for a ${p.direction}`
        );
        return;
      }
    }
    const payload: Record<string, unknown> = {
      ticket: p.ticket,
      reason: "operator_modify",
    };
    if (sl !== null) payload.stop_price = sl;
    if (tp !== null) payload.target_price = tp;
    const ok = await runAction(
      () => busCall(positionCommand("modify", p.instanceId as string), payload),
      {
        success: `SL/TP queued for ticket ${p.ticket}`,
        successDetail: [sl !== null ? `SL ${sl}` : null, tp !== null ? `TP ${tp}` : null]
          .filter(Boolean)
          .join(" · "),
      }
    );
    if (ok) patchPosDraft(p, { sl: "", tp: "" });
  }

  async function startInstance(id: string): Promise<void> {
    setBusy(id);
    setActionMsg(null);
    try {
      const r = await busCall(`strategy.start_request.${id}`);
      if (!r.ok) {
        setActionMsg(`Start ${id} failed: ${r.error?.message ?? r.error?.code ?? "unknown"}`);
      } else if (r.result && (r.result as { applied?: boolean }).applied === false) {
        setActionMsg(`Start ${id}: ${(r.result as { reason?: string }).reason ?? "no-op"}`);
      }
    } finally {
      setBusy(null);
    }
  }

  async function stopInstance(id: string): Promise<void> {
    setBusy(id);
    setActionMsg(null);
    try {
      const r = await busCall(`strategy.stop_request.${id}`);
      if (!r.ok) {
        setActionMsg(`Stop ${id} failed: ${r.error?.message ?? r.error?.code ?? "unknown"}`);
      }
    } finally {
      setBusy(null);
    }
  }

  async function accountAction(accountId: string, action: "start" | "stop"): Promise<void> {
    setBusy(`acct-${accountId}`);
    setActionMsg(null);
    try {
      const targets = instances.filter((i) => i.account_id === accountId);
      const failures: string[] = [];
      for (const t of targets) {
        const r = await busCall(`strategy.${action}_request.${t.instance_id}`);
        if (!r.ok) {
          failures.push(`${t.instance_id}: ${r.error?.message ?? r.error?.code ?? "failed"}`);
        }
      }
      if (failures.length > 0) {
        setActionMsg(`${action} ${accountId}: ${failures.join("; ")}`);
      }
    } finally {
      setBusy(null);
    }
  }

  const instancesByAccount = useMemo(() => {
    const map: Record<string, InstanceRow[]> = {};
    for (const inst of instances) {
      (map[inst.account_id] ??= []).push(inst);
    }
    return map;
  }, [instances]);

  const instancesByGroup = useMemo(() => {
    const map: Record<string, InstanceRow[]> = {};
    for (const inst of instances) {
      (map[inst.run_tag || "default"] ??= []).push(inst);
    }
    return map;
  }, [instances]);

  const running = instances.filter((i) => i.status === "running").length;
  const confirmingPosition = confirming?.position ?? null;

  return (
    <div className={styles.page}>
      <PageHeader
        title="Overview"
        description="What your accounts are worth right now, what is open, and what needs a decision."
        actions={<KillSwitch />}
      />

      {actionMsg && (
        <div className={styles.alertRow} data-testid="home-action-error" role="alert">
          <span>{actionMsg}</span>
          <Button variant="ghost" size="sm" onClick={() => setActionMsg(null)}>
            Dismiss
          </Button>
        </div>
      )}

      {crisisActive && (
        <div className={styles.alertRow} data-testid="crisis-banner" role="alert">
          <span>
            <strong>Crisis active.</strong> New entries are blocked; use Resume in the sidebar to
            re-enable trading.
          </span>
        </div>
      )}

      <Card>
        <CardBody>
          <StatRow>
            <Stat
              label="Equity"
              value={accounts.length === 0 ? "—" : money(totals.equity)}
              hint={accounts.length === 0 ? "No account state yet" : `Balance ${money(totals.balance)}`}
            />
            <Stat
              label="Floating P&L"
              value={accounts.length === 0 ? "—" : money(totals.floating, true)}
              trend={totals.floating > 0 ? "up" : totals.floating < 0 ? "down" : null}
              hint={`${allPositions.length} open position${allPositions.length === 1 ? "" : "s"}`}
            />
            <Stat
              label="Realized today"
              value={accounts.length === 0 ? "—" : money(totals.dayPnl, true)}
              trend={totals.dayPnl > 0 ? "up" : totals.dayPnl < 0 ? "down" : null}
              hint="Closed trades, UTC day"
            />
            <Stat
              label="Daily drawdown"
              value={accounts.length === 0 ? "—" : `${totals.worstDd.toFixed(2)}%`}
              tone={totals.worstDd >= 4 ? "danger" : totals.worstDd >= 2.5 ? "warn" : "neutral"}
              hint={running === 0 ? "No instance running" : `${running} of ${instances.length} running`}
            />
          </StatRow>
        </CardBody>
      </Card>

      <Card flush>
        <CardHeader
          title="Accounts"
          meta={<Badge>{accounts.length}</Badge>}
          subtitle="Live state per account, with start/stop for everything on it."
        />
        {accounts.length === 0 ? (
          <EmptyState
            title="No account state yet"
            description="The brain publishes an account snapshot on every candle and on demand. Start a brain and the numbers appear here."
            compact
          />
        ) : (
          <Table dense label="Accounts">
            <thead>
              <tr>
                <Th>Account</Th>
                <Th align="right">Balance</Th>
                <Th align="right">Equity</Th>
                <Th align="right">Floating</Th>
                <Th align="right">DD today</Th>
                <Th align="right">DD total</Th>
                <Th align="right">Open</Th>
                <Th align="right">Lots</Th>
                <Th>Curve</Th>
                <Th align="right">Actions</Th>
              </tr>
            </thead>
            <tbody>
              {accounts.map((acct) => {
                const pnl = pnlByAccount[acct.accountId];
                return (
                  <tr key={acct.accountId}>
                    <Td>
                      <span className={styles.accountCell}>
                        <span className={styles.mono}>{acct.accountId}</span>
                        {pnl && (
                          <Tooltip label={`Realized — today ${money(pnl.day, true)} · 7d ${money(pnl.week, true)} · 30d ${money(pnl.month, true)} · total ${money(pnl.total, true)}`}>
                            <span className={styles.pnlHint}>{money(pnl.day, true)} today</span>
                          </Tooltip>
                        )}
                      </span>
                    </Td>
                    <Td align="right" className="num">
                      {money(acct.balance)}
                    </Td>
                    <Td align="right" className="num">
                      {money(acct.equity)}
                    </Td>
                    <Td align="right" className={toneClass(acct.floatingPnlUsd)}>
                      {money(acct.floatingPnlUsd, true)}
                    </Td>
                    <Td align="right" className="num">
                      {acct.ddTodayPct.toFixed(2)}%
                    </Td>
                    <Td align="right" className="num">
                      {acct.ddTotalPct.toFixed(2)}%
                    </Td>
                    <Td align="right" className="num">
                      {acct.openPositionsCount}
                    </Td>
                    <Td align="right" className="num">
                      {(acct.openPositionsLots ?? 0).toFixed(2)}
                    </Td>
                    <Td>
                      <Sparkline values={(equityByAccount[acct.accountId] ?? []).map((p) => p.equity)} />
                    </Td>
                    <Td align="right">
                      <span className={styles.rowActions}>
                        <Button
                          size="sm"
                          onClick={() => void accountAction(acct.accountId, "start")}
                          busy={busy === `acct-${acct.accountId}`}
                          data-testid={`acct-start-${acct.accountId}`}
                        >
                          Start all
                        </Button>
                        <Button
                          size="sm"
                          onClick={() => void accountAction(acct.accountId, "stop")}
                          busy={busy === `acct-${acct.accountId}`}
                          data-testid={`acct-stop-${acct.accountId}`}
                        >
                          Stop all
                        </Button>
                      </span>
                    </Td>
                  </tr>
                );
              })}
            </tbody>
          </Table>
        )}
      </Card>

      <Card flush>
        <CardHeader
          title="Open positions"
          meta={<Badge tone={allPositions.length > 0 ? "accent" : "neutral"}>{allPositions.length}</Badge>}
          subtitle="Close, take partial profit, move to break-even or set levels — each fills at the next bar open."
        />
        {allPositions.length === 0 ? (
          <EmptyState
            title="No open positions"
            description="A strategy's entry shows up here as soon as the paper or broker fill engine confirms it."
            compact
          />
        ) : (
          <Table dense label="Open positions" data-testid="open-positions">
            <thead>
              <tr>
                <Th>Account</Th>
                <Th>Ticket</Th>
                <Th>Instrument</Th>
                <Th>Dir</Th>
                <Th align="right">Lots</Th>
                <Th align="right">Entry</Th>
                <Th align="right">SL</Th>
                <Th align="right">TP</Th>
                <Th align="right">P&L</Th>
                <Th align="right">R</Th>
                <Th align="right">Actions</Th>
              </tr>
            </thead>
            <tbody>
              {allPositions.map((p) => (
                <tr key={`${p.accountId}-${p.ticket}`}>
                  <Td className={styles.mono}>{p.accountId}</Td>
                  <Td className={styles.mono}>{p.ticket}</Td>
                  <Td className={styles.mono}>{p.instrument}</Td>
                  <Td className={p.direction === "long" ? "text-ok" : "text-danger"}>
                    {p.direction}
                  </Td>
                  <Td align="right" className="num">
                    {p.lots.toFixed(2)}
                  </Td>
                  <Td align="right" className="num">
                    {p.entryPrice}
                  </Td>
                  <Td align="right" className="num">
                    {p.stopPrice}
                  </Td>
                  <Td align="right" className="num">
                    {p.targetPrice}
                  </Td>
                  <Td align="right" className={toneClass(p.unrealizedPnlUsd)}>
                    {money(p.unrealizedPnlUsd, true)}
                  </Td>
                  <Td align="right" className={toneClass(p.currentR)}>
                    {p.currentR.toFixed(2)}R
                  </Td>
                  <Td align="right">
                    <span className={styles.posActions}>
                      <Button
                        size="sm"
                        onClick={() => requestClose(p)}
                        disabled={actionBusy || !p.instanceId}
                        data-testid={`pos-close-${p.ticket}`}
                      >
                        Close
                      </Button>
                      <Input
                        className={styles.microInput}
                        value={posDraft(p).frac}
                        aria-label="Percent of the position to close"
                        title="Percent of the position to close"
                        onChange={(e) => patchPosDraft(p, { frac: e.target.value })}
                        data-testid={`pos-frac-${p.ticket}`}
                      />
                      <Button
                        size="sm"
                        onClick={() => requestPartialClose(p)}
                        disabled={actionBusy || !p.instanceId}
                        data-testid={`pos-partial-${p.ticket}`}
                      >
                        Partial
                      </Button>
                      <Button
                        size="sm"
                        onClick={() => void moveToBreakeven(p)}
                        disabled={actionBusy || !p.instanceId}
                        title="Move the stop to the entry price (engine-derived)"
                        data-testid={`pos-be-${p.ticket}`}
                      >
                        BE
                      </Button>
                      <Input
                        className={styles.microInput}
                        value={posDraft(p).sl}
                        placeholder="SL"
                        aria-label="New stop loss"
                        title="New stop loss"
                        onChange={(e) => patchPosDraft(p, { sl: e.target.value })}
                        data-testid={`pos-sl-${p.ticket}`}
                      />
                      <Input
                        className={styles.microInput}
                        value={posDraft(p).tp}
                        placeholder="TP"
                        aria-label="New take profit"
                        title="New take profit"
                        onChange={(e) => patchPosDraft(p, { tp: e.target.value })}
                        data-testid={`pos-tp-${p.ticket}`}
                      />
                      <Button
                        size="sm"
                        onClick={() => void setLevels(p)}
                        disabled={actionBusy || !p.instanceId}
                        data-testid={`pos-levels-${p.ticket}`}
                      >
                        Set
                      </Button>
                    </span>
                  </Td>
                </tr>
              ))}
            </tbody>
          </Table>
        )}
      </Card>

      <Card flush>
        <CardHeader
          title="Instances"
          meta={<Badge>{instances.length}</Badge>}
          actions={
            <div className={styles.segmented} role="group" aria-label="Group instances by">
              {(["instance", "account", "group"] as const).map((t) => (
                <button
                  key={t}
                  type="button"
                  className={
                    instancesTab === t ? `${styles.segment} ${styles.segmentActive}` : styles.segment
                  }
                  aria-pressed={instancesTab === t}
                  onClick={() => setInstancesTab(t)}
                  data-testid={`tab-${t}`}
                >
                  {t === "instance" ? "Instance" : t === "account" ? "Account" : "Group"}
                </button>
              ))}
            </div>
          }
        />
        {instances.length === 0 ? (
          <EmptyState
            title="No instances yet"
            description="Spawn a strategy against an account from Strategies — it appears here with its own start/stop."
            compact
          />
        ) : instancesTab === "instance" ? (
          <Table dense label="Instances">
            <thead>
              <tr>
                <Th>Instance</Th>
                <Th>Strategy</Th>
                <Th>Account</Th>
                <Th>Status</Th>
                <Th align="right">Actions</Th>
              </tr>
            </thead>
            <tbody>
              {instances.map((row) => (
                <tr key={row.instance_id} data-testid={`inst-${row.instance_id}`}>
                  <Td className={styles.mono}>{row.instance_id}</Td>
                  <Td className={styles.mono}>{row.strategy_id}</Td>
                  <Td className={styles.mono}>{row.account_id}</Td>
                  <Td data-testid={`status-${row.instance_id}`}>
                    <Badge tone={row.status === "running" ? "ok" : "neutral"} dot>
                      {row.status}
                    </Badge>
                  </Td>
                  <Td align="right">
                    <span className={styles.rowActions}>
                      <Button
                        size="sm"
                        onClick={() => void startInstance(row.instance_id)}
                        disabled={busy === row.instance_id || row.status === "running"}
                        data-testid={`start-${row.instance_id}`}
                      >
                        Start
                      </Button>
                      <Button
                        size="sm"
                        onClick={() => void stopInstance(row.instance_id)}
                        disabled={busy === row.instance_id || row.status !== "running"}
                        data-testid={`stop-${row.instance_id}`}
                      >
                        Stop
                      </Button>
                    </span>
                  </Td>
                </tr>
              ))}
            </tbody>
          </Table>
        ) : (
          <div className={styles.groupList}>
            {Object.entries(
              instancesTab === "account" ? instancesByAccount : instancesByGroup
            ).map(([key, rows]) => (
              <div key={key} className={styles.group}>
                <div className={styles.groupHeader}>
                  <span className={styles.groupName}>
                    {instancesTab === "account" ? key : `group: ${key}`}
                  </span>
                  <span className={styles.groupMeta}>
                    {rows.filter((r) => r.status === "running").length}/{rows.length} running
                  </span>
                  {instancesTab === "account" && (
                    <span className={styles.rowActions}>
                      <Button size="sm" onClick={() => void accountAction(key, "start")}>
                        Start all
                      </Button>
                      <Button size="sm" onClick={() => void accountAction(key, "stop")}>
                        Stop all
                      </Button>
                    </span>
                  )}
                </div>
                {rows.map((row) => (
                  <div key={row.instance_id} className={styles.groupRow}>
                    <span className={styles.mono}>{row.strategy_id}</span>
                    {instancesTab === "group" && (
                      <span className={`${styles.mono} text-muted`}>{row.account_id}</span>
                    )}
                    <Badge tone={row.status === "running" ? "ok" : "neutral"} dot>
                      {row.status}
                    </Badge>
                    <span className={styles.rowActions}>
                      <Button size="sm" onClick={() => void startInstance(row.instance_id)}>
                        Start
                      </Button>
                      <Button size="sm" onClick={() => void stopInstance(row.instance_id)}>
                        Stop
                      </Button>
                    </span>
                  </div>
                ))}
              </div>
            ))}
          </div>
        )}
      </Card>

      <div className={styles.twoCol}>
        <AlertFeed />
        <Card flush>
          <CardHeader title="Activity" subtitle="Spawns, fills and rejects from this session." />
          {logLines.length === 0 ? (
            <EmptyState
              title="Nothing yet"
              description="Events appear here as the brain works."
              compact
            />
          ) : (
            <ul className={styles.logList} data-testid="log-feed">
              {logLines.slice(0, 50).map((line, idx) => (
                <li key={`${line.ts}-${idx}`} className={styles.logLine}>
                  <span className={styles.logTopic}>{line.topic}</span>
                  <span className={styles.logPayload}>
                    {JSON.stringify(line.payload).slice(0, 160)}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>

      <details className={styles.health}>
        <summary className={styles.healthSummary}>
          <span>Platform health</span>
          <Badge
            tone={modulesOnline === KNOWN_MODULES.length ? "ok" : modulesOnline > 0 ? "warn" : "danger"}
            dot
          >
            {modulesOnline}/{KNOWN_MODULES.length} modules online
          </Badge>
          <span className={styles.healthHint}>
            {Object.keys(modules).length === 0 ? "no heartbeats seen yet" : "click to inspect"}
          </span>
        </summary>
        <div className={styles.moduleGrid}>
          {KNOWN_MODULES.map((name) => {
            const matched = resolveModuleName(name, Object.keys(modules));
            const state = ledState(matched ? modules[matched] : undefined);
            return (
              <div key={name} className={styles.moduleRow} title={`${name}: ${state}`}>
                <LED state={state} />
                <span className={styles.mono}>{name}</span>
              </div>
            );
          })}
        </div>
      </details>

      <ConfirmDialog
        open={confirming !== null}
        onOpenChange={(open) => !open && setConfirming(null)}
        title={confirming?.kind === "partial" ? "Partial close" : "Close position"}
        description={
          confirmingPosition
            ? confirming?.kind === "partial"
              ? `Close ${posDraft(confirmingPosition).frac}% of ticket ${confirmingPosition.ticket} (${confirmingPosition.instrument}) at the next bar open.`
              : `Close ticket ${confirmingPosition.ticket} (${confirmingPosition.instrument}, ${confirmingPosition.lots} lots) at the next bar open.`
            : ""
        }
        confirmLabel={confirming?.kind === "partial" ? "Close portion" : "Close position"}
        tone="danger"
        busy={actionBusy}
        onConfirm={() => {
          const pending = confirming;
          setConfirming(null);
          if (!pending) return;
          if (pending.kind === "close") void confirmClose(pending.position);
          else void confirmPartialClose(pending.position);
        }}
      />
    </div>
  );
}
