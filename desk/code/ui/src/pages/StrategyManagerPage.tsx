// Strategies — master-detail.
//
// The list answers "what is deployed and how is it doing"; the panel answers
// "what is this one doing and what can I do to it". Everything that changes
// state lives in the panel footer, so a row is never a wall of buttons.
//
// Read side: analytics.request.{strategies_list, accounts_list, instances_list,
//            strategy_stats, strategies_problems}
// Write side: strategy.{spawn_request, start/pause/resume/stop/despawn_request}.<id>
//             config.{set_instance_risk, set_account}

import { useEffect, useMemo, useState } from "react";
import { busCall, busSubscribe, onBusEvent } from "../ipc/client";
import { callCommand, useAction } from "../lib/useAction";
import { matchesPattern, rescanTemplatesTopic, strategyCommand } from "../lib/topics";
import { toast } from "../store/toastStore";
import { useBusStore } from "../store/busStore";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { Card, CardBody, CardFooter, CardHeader } from "../ui/Card";
import { ConfirmDialog, Dialog } from "../ui/Dialog";
import { EmptyState } from "../ui/EmptyState";
import { Checkbox, Field, Input, Select } from "../ui/Field";
import { PageHeader } from "../ui/PageHeader";
import { Stat, StatRow } from "../ui/Stat";
import { Table, Td, Th } from "../ui/Table";
import { Tooltip } from "../ui/Tooltip";
import styles from "./StrategyManagerPage.module.css";

interface StrategyRow {
  strategy_id: string;
  name: string;
  magic_base: number;
  template_version: string;
  status: string;
  enabled: boolean;
  bucket_b: Record<string, unknown>;
  variants: Record<string, Record<string, unknown>>;
}

interface AccountRow {
  account_id: string;
  broker: string;
  account_type: string;
  status: string;
  daily_dd_budget_pct: number;
  initial_balance_usd: number | null;
}

interface InstanceRow {
  instance_id: string;
  strategy_id: string;
  account_id: string;
  run_tag: string;
  instance_path: string;
  status: string;
  risk_per_trade_pct: number | null;
}

interface StatsRow {
  strategy_id: string;
  account_type: string;
  trade_count: number;
  win_count: number;
  loss_count: number;
  win_rate: number;
  avg_r: number;
  cum_r: number;
  normalized_pnl_usd: number;
  best_r: number;
  worst_r: number;
}

interface TemplateProblem {
  folder: string;
  path: string;
  strategy_id: string | null;
  reason: string;
  detail: string;
}

interface TemplateScan {
  root: string;
  root_display?: string;
  loaded: string[];
  problems: TemplateProblem[];
}

interface RescanResult {
  root: string;
  root_display?: string;
  loaded: string[];
  added: string[];
  removed: string[];
  problems: { folder: string; reason: string }[];
}

const REFRESH_TOPICS = [
  "strategy.spawn_completed.**",
  "strategy.spawn_failed.**",
  "strategy.state.**",
  "strategy.trade_closed.**",
];

export function StrategyManagerPage(): JSX.Element {
  const [strategies, setStrategies] = useState<StrategyRow[]>([]);
  const [accounts, setAccounts] = useState<AccountRow[]>([]);
  const [instances, setInstances] = useState<InstanceRow[]>([]);
  const [stats, setStats] = useState<Record<string, StatsRow>>({});
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [templateScan, setTemplateScan] = useState<TemplateScan | null>(null);
  const [rescanning, setRescanning] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const { busy: actionBusy, run: runAction } = useAction();
  const reconnectEpoch = useBusStore((s) => s.reconnectEpoch);

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [spawnOpen, setSpawnOpen] = useState(false);
  const [removing, setRemoving] = useState<string | null>(null);

  const [riskDrafts, setRiskDrafts] = useState<Record<string, string>>({});
  const [acctDrafts, setAcctDrafts] = useState<Record<string, { ib: string; dd: string }>>({});

  // Spawn form
  const [formStrategy, setFormStrategy] = useState("");
  const [formAccount, setFormAccount] = useState("");
  const [formRunTag, setFormRunTag] = useState("manual");
  const [formAutoStart, setFormAutoStart] = useState(true);
  const [formOverrides, setFormOverrides] = useState<Record<string, string>>({});
  const [formVariant, setFormVariant] = useState("");

  const selected = useMemo(
    () => instances.find((i) => i.instance_id === selectedId) ?? null,
    [instances, selectedId]
  );
  const selectedStrategy = useMemo(
    () => strategies.find((s) => s.strategy_id === selected?.strategy_id) ?? null,
    [strategies, selected]
  );
  const selectedStats = selected ? stats[selected.strategy_id] : undefined;
  const selectedBucketB = selectedStrategy?.bucket_b ?? {};
  const spawnBucketB = useMemo(
    () => (strategies.find((s) => s.strategy_id === formStrategy)?.bucket_b ?? {}) as Record<string, unknown>,
    [strategies, formStrategy]
  );

  // Keep a selection at all times: the panel is where every action lives.
  useEffect(() => {
    if (instances.length === 0) {
      setSelectedId(null);
      return;
    }
    if (!selectedId || !instances.some((i) => i.instance_id === selectedId)) {
      setSelectedId(instances[0].instance_id);
    }
  }, [instances, selectedId]);

  function selectVariant(strategyId: string, name: string): void {
    setFormVariant(name);
    const preset = strategies.find((s) => s.strategy_id === strategyId)?.variants?.[name] ?? {};
    const drafts: Record<string, string> = {};
    for (const [k, v] of Object.entries(preset)) drafts[k] = String(v);
    setFormOverrides(drafts);
  }

  async function refresh(): Promise<void> {
    setLoading(true);
    setError(null);
    try {
      const [stratResp, accResp, instResp, statsResp, probResp] = await Promise.all([
        busCall("analytics.request.strategies_list"),
        busCall("analytics.request.accounts_list"),
        busCall("analytics.request.instances_list"),
        busCall("analytics.request.strategy_stats"),
        busCall("analytics.request.strategies_problems"),
      ]);
      if (stratResp.ok) setStrategies(stratResp.result as StrategyRow[]);
      if (accResp.ok) setAccounts(accResp.result as AccountRow[]);
      if (instResp.ok) setInstances(instResp.result as InstanceRow[]);
      if (probResp.ok) {
        const scan = probResp.result as TemplateScan | null;
        setTemplateScan(
          scan && Array.isArray(scan.problems)
            ? { ...scan, loaded: Array.isArray(scan.loaded) ? scan.loaded : [] }
            : null
        );
      }
      if (statsResp.ok) {
        const map: Record<string, StatsRow> = {};
        for (const row of statsResp.result as StatsRow[]) {
          map[row.strategy_id] = row;
        }
        setStats(map);
      }
      const firstError =
        (!stratResp.ok && stratResp.error?.message) ||
        (!accResp.ok && accResp.error?.message) ||
        (!instResp.ok && instResp.error?.message) ||
        (!statsResp.ok && statsResp.error?.message);
      if (firstError) setError(firstError);
    } finally {
      setLoading(false);
    }
  }

  async function rescanTemplates(): Promise<void> {
    setRescanning(true);
    try {
      const result = await callCommand(rescanTemplatesTopic());
      if (!result.ok) {
        const code = result.error?.code ?? "error";
        toast("error", "Folder rescan failed", `${code}: ${result.error?.message ?? "unknown error"}`);
        return;
      }
      const scan = result.result as RescanResult;
      const added = scan.added?.length ?? 0;
      const problems = scan.problems?.length ?? 0;
      toast(
        problems > 0 ? "info" : "success",
        added > 0
          ? `${added} new template${added === 1 ? "" : "s"} ready to spawn`
          : "Templates are up to date",
        problems > 0
          ? `${problems} folder${problems === 1 ? "" : "s"} rejected — see below`
          : `${scan.loaded?.length ?? 0} loaded from ${scan.root_display ?? scan.root}`
      );
      await refresh();
    } catch (error) {
      toast("error", "Folder rescan failed", error instanceof Error ? error.message : String(error));
    } finally {
      setRescanning(false);
    }
  }

  useEffect(() => {
    void refresh();
    REFRESH_TOPICS.forEach((p) => void busSubscribe(p));    const unsub = onBusEvent(({ topic }) => {
      if (REFRESH_TOPICS.some((p) => matchesPattern(p, topic))) {
        void refresh();
      }
    });
    return () => unsub();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (reconnectEpoch > 0) void refresh();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reconnectEpoch]);

  async function spawn(): Promise<void> {
    if (!formStrategy || !formAccount || !formRunTag.trim()) {
      setError("strategy, account, and run_tag are required");
      return;
    }
    // Only knobs the operator actually changed, coerced to the template default's
    // type — an untouched field means "use the template default".
    const overrides: Record<string, unknown> = {};
    let coerceErr: string | null = null;
    for (const [k, raw] of Object.entries(formOverrides)) {
      if (raw.trim() === "") continue;
      const def = spawnBucketB[k];
      let val: unknown = raw;
      if (typeof def === "number") {
        const n = Number(raw);
        if (Number.isNaN(n)) {
          coerceErr = `${k} must be a number`;
          break;
        }
        val = n;
      } else if (typeof def === "boolean") {
        val = raw === "true";
      }
      if (val !== def) overrides[k] = val;
    }
    if (coerceErr) {
      setError(coerceErr);
      return;
    }
    setBusy("spawn");
    setError(null);
    try {
      const r = await busCall(
        "strategy.spawn_request",
        {
          strategy_id: formStrategy,
          account_id: formAccount,
          run_tag: formRunTag.trim(),
          auto_start: formAutoStart,
          ...(Object.keys(overrides).length > 0 ? { overrides } : {}),
        },
        15_000,
        // Double-click protection: the same strategy+account+run_tag is one command.
        `spawn:${formStrategy}:${formAccount}:${formRunTag.trim()}`
      );
      if (!r.ok) {
        setError(`Spawn failed: ${r.error?.message ?? r.error?.code ?? "unknown error"}`);
      } else {
        setSpawnOpen(false);
        setTimeout(() => void refresh(), 300);
      }
    } finally {
      setBusy(null);
    }
  }

  async function saveRisk(id: string, current: number | null): Promise<void> {
    const raw = riskDrafts[id] ?? (current != null ? String(current) : "");
    const val = parseFloat(raw);
    if (!(val > 0)) {
      setError("risk% must be a number > 0");
      return;
    }
    setBusy(id);
    setError(null);
    try {
      const r = await busCall(
        `config.set_instance_risk.${id}`,
        { risk_per_trade_pct: val },
        20_000
      );
      if (!r.ok) {
        setError(`Risk update failed: ${r.error?.message ?? r.error?.code ?? "unknown error"}`);
      } else {
        setTimeout(() => void refresh(), 300);
      }
    } finally {
      setBusy(null);
    }
  }

  async function saveAccount(id: string, cur: AccountRow): Promise<void> {
    const draft = acctDrafts[id] ?? {
      ib: cur.initial_balance_usd != null ? String(cur.initial_balance_usd) : "",
      dd: String(cur.daily_dd_budget_pct),
    };
    const payload: Record<string, unknown> = {};
    if (draft.ib.trim() !== "") {
      const ib = parseFloat(draft.ib);
      if (!(ib > 0)) {
        setError("initial balance must be > 0");
        return;
      }
      payload.initial_balance_usd = ib;
    }
    if (draft.dd.trim() !== "") {
      const dd = parseFloat(draft.dd);
      if (!(dd > 0 && dd <= 100)) {
        setError("daily DD budget must be in (0, 100]");
        return;
      }
      payload.daily_dd_budget_pct = dd;
    }
    setBusy(`acct-${id}`);
    setError(null);
    try {
      const r = await busCall(`config.set_account.${id}`, payload);
      if (!r.ok) {
        setError(`Account update failed: ${r.error?.message ?? r.error?.code ?? "unknown error"}`);
      } else {
        setTimeout(() => void refresh(), 300);
      }
    } finally {
      setBusy(null);
    }
  }

  async function startInstance(id: string): Promise<void> {
    await runAction(() => busCall(strategyCommand("start", id)), {
      success: `Instance ${id} started`,
    });
  }

  async function stopInstance(id: string): Promise<void> {
    await runAction(() => busCall(strategyCommand("stop", id)), {
      success: `Instance ${id} stopped`,
    });
  }

  async function pauseInstance(id: string): Promise<void> {
    await runAction(() => busCall(strategyCommand("pause", id)), {
      success: `Instance ${id} paused`,
    });
  }

  async function resumeInstance(id: string): Promise<void> {
    await runAction(() => busCall(strategyCommand("resume", id)), {
      success: `Instance ${id} resumed`,
    });
  }

  async function despawnInstance(id: string): Promise<void> {
    setRemoving(null);
    const ok = await runAction(() => busCall(strategyCommand("despawn", id), {}, 20_000), {
      success: `Instance ${id} removed`,
    });
    if (ok) void refresh();
  }

  const riskValue =
    selected != null
      ? (riskDrafts[selected.instance_id] ??
        (selected.risk_per_trade_pct != null ? String(selected.risk_per_trade_pct) : ""))
      : "";
  const templateProblems = templateScan?.problems ?? [];

  return (
    <div className={styles.page}>
      <PageHeader
        title="Strategies"
        description="Spawn a strategy against an account, then start, pause or remove it here."
        actions={
          <>
            <Button onClick={() => void refresh()} busy={loading} data-testid="refresh-btn">
              Refresh
            </Button>
            <Button variant="primary" onClick={() => setSpawnOpen(true)} data-testid="spawn-open">
              Spawn instance
            </Button>
          </>
        }
      />

      {error && (
        <div className={styles.alertRow} role="alert" data-testid="sm-error">
          <span>{error}</span>
          <Button variant="ghost" size="sm" onClick={() => setError(null)}>
            Dismiss
          </Button>
        </div>
      )}

      <div className={styles.split}>
        <Card flush className={styles.listCard}>
          <CardHeader
            title="Instances"
            meta={<Badge>{instances.length}</Badge>}
            subtitle="Select one to configure it."
          />
          {instances.length === 0 ? (
            <EmptyState
              title="No instances yet"
              description="Spawn one to deploy a strategy on an account."
              action={
                <Button variant="primary" size="sm" onClick={() => setSpawnOpen(true)}>
                  Spawn instance
                </Button>
              }
              compact
            />
          ) : (
            <ul className={styles.list} role="listbox" aria-label="Instances">
              {instances.map((row) => {
                const stat = stats[row.strategy_id];
                const isSelected = row.instance_id === selectedId;
                return (
                  <li key={row.instance_id}>
                    <button
                      type="button"
                      role="option"
                      aria-selected={isSelected}
                      className={isSelected ? `${styles.item} ${styles.itemActive}` : styles.item}
                      onClick={() => setSelectedId(row.instance_id)}
                      data-testid={`row-${row.instance_id}`}
                    >
                      <span className={styles.itemTop}>
                        <span className={styles.itemName}>{row.strategy_id}</span>
                        <Badge tone={row.status === "running" ? "ok" : "neutral"} dot>
                          {row.status}
                        </Badge>
                      </span>
                      <span className={styles.itemMeta}>
                        {row.account_id} · {row.run_tag}
                      </span>
                      <span className={styles.itemStats}>
                        {stat ? fmtStats(stat) : "no trades yet"}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </Card>

        <Card>
          {selected === null ? (
            <EmptyState
              title="Nothing selected"
              description="Pick an instance on the left to see its numbers and controls."
              compact
            />
          ) : (
            <>
              <CardHeader
                title={selected.strategy_id}
                meta={
                  <Badge tone={selected.status === "running" ? "ok" : "neutral"} dot>
                    {selected.status}
                  </Badge>
                }
                subtitle={
                  <span className={styles.mono}>
                    {selected.instance_id} · {selected.account_id} · {selected.run_tag}
                  </span>
                }
              />
              <CardBody>
                <div data-testid={`stats-${selected.instance_id}`}>
                  <StatRow>
                    <Stat
                      label="Trades"
                      value={selectedStats ? selectedStats.trade_count : 0}
                      hint={
                        selectedStats && selectedStats.trade_count > 0
                          ? `${selectedStats.win_count}W / ${selectedStats.loss_count}L`
                          : "no closed trades yet"
                      }
                    />
                    <Stat
                      label="Win rate"
                      value={selectedStats ? `${(selectedStats.win_rate * 100).toFixed(0)}%` : "—"}
                      hint="paper environment"
                    />
                    <Stat
                      label="Cumulative"
                      value={selectedStats ? fmtR(selectedStats.cum_r) : "—"}
                      trend={
                        selectedStats
                          ? selectedStats.cum_r > 0
                            ? "up"
                            : selectedStats.cum_r < 0
                              ? "down"
                              : null
                          : null
                      }
                      hint={
                        selectedStats
                          ? `${fmtUsd(selectedStats.normalized_pnl_usd)} at 1% of $100k`
                          : ""
                      }
                    />
                    <Stat
                      label="Avg R"
                      value={selectedStats ? `${selectedStats.avg_r.toFixed(2)}R` : "—"}
                      hint={
                        selectedStats
                          ? `best ${selectedStats.best_r.toFixed(2)}R · worst ${selectedStats.worst_r.toFixed(2)}R`
                          : ""
                      }
                    />
                  </StatRow>
                </div>

                <div className={styles.configRow}>
                  <Field
                    label="Risk per trade %"
                    hint="Sizing for this instance; saving persists it and reloads the instance in place."
                  >
                    {({ id, describedBy }) => (
                      <div className={styles.inlineControl}>
                        <Input
                          id={id}
                          aria-describedby={describedBy}
                          value={riskValue}
                          placeholder="template default"
                          inputMode="decimal"
                          onChange={(e) =>
                            setRiskDrafts({
                              ...riskDrafts,
                              [selected.instance_id]: e.target.value,
                            })
                          }
                          data-testid={`risk-input-${selected.instance_id}`}
                        />
                        <Button
                          onClick={() =>
                            void saveRisk(selected.instance_id, selected.risk_per_trade_pct)
                          }
                          busy={busy === selected.instance_id}
                          data-testid={`risk-save-${selected.instance_id}`}
                        >
                          Save
                        </Button>
                      </div>
                    )}
                  </Field>

                  <div className={styles.facts}>
                    <p className={styles.factRow}>
                      <span>Template</span>
                      <span className={styles.mono}>
                        {selectedStrategy
                          ? `${selectedStrategy.template_version} · magic base ${selectedStrategy.magic_base}`
                          : "unknown"}
                      </span>
                    </p>
                    <p className={styles.factRow}>
                      <span>Config knobs</span>
                      <span className={styles.mono}>
                        {Object.keys(selectedBucketB).length === 0
                          ? "none"
                          : Object.keys(selectedBucketB).join(", ")}
                      </span>
                    </p>
                  </div>
                </div>
              </CardBody>
              <CardFooter>
                <Button
                  size="sm"
                  onClick={() => void startInstance(selected.instance_id)}
                  disabled={actionBusy || selected.status === "running"}
                  data-testid={`start-${selected.instance_id}`}
                >
                  Start
                </Button>
                <Tooltip label="Stop the instance and keep its state for a later resume">
                  <Button
                    size="sm"
                    onClick={() => void pauseInstance(selected.instance_id)}
                    disabled={actionBusy || selected.status !== "running"}
                    data-testid={`pause-${selected.instance_id}`}
                  >
                    Pause
                  </Button>
                </Tooltip>
                <Button
                  size="sm"
                  onClick={() => void resumeInstance(selected.instance_id)}
                  disabled={actionBusy || selected.status === "running"}
                  data-testid={`resume-${selected.instance_id}`}
                >
                  Resume
                </Button>
                <Button
                  size="sm"
                  onClick={() => void stopInstance(selected.instance_id)}
                  disabled={actionBusy || selected.status === "stopped"}
                  data-testid={`stop-${selected.instance_id}`}
                >
                  Stop
                </Button>
                <span className={styles.spacer} />
                <Button
                  size="sm"
                  variant="danger"
                  onClick={() => setRemoving(selected.instance_id)}
                  disabled={actionBusy}
                  data-testid={`despawn-${selected.instance_id}`}
                >
                  Remove
                </Button>
              </CardFooter>
            </>
          )}
        </Card>
      </div>

      <Card flush>
        <CardHeader
          title="Account settings"
          meta={<Badge>{accounts.length}</Badge>}
          subtitle="The platform-level numbers the risk engine anchors on."
        />
        {accounts.length === 0 ? (
          <EmptyState
            title="No accounts"
            description="Add a broker account in Accounts — a paper account is seeded on first run."
            compact
          />
        ) : (
          <Table dense label="Account settings">
            <thead>
              <tr>
                <Th>Account</Th>
                <Th>Type</Th>
                <Th>Broker</Th>
                <Th>Initial balance $</Th>
                <Th>Daily DD %</Th>
                <Th align="right">Actions</Th>
              </tr>
            </thead>
            <tbody>
              {accounts.map((a) => {
                const draft = acctDrafts[a.account_id] ?? {
                  ib: a.initial_balance_usd != null ? String(a.initial_balance_usd) : "",
                  dd: String(a.daily_dd_budget_pct),
                };
                const setDraft = (patch: Partial<{ ib: string; dd: string }>): void =>
                  setAcctDrafts({ ...acctDrafts, [a.account_id]: { ...draft, ...patch } });
                return (
                  <tr key={a.account_id} data-testid={`acct-row-${a.account_id}`}>
                    <Td className={styles.mono}>{a.account_id}</Td>
                    <Td>{a.account_type}</Td>
                    <Td className="text-secondary">{a.broker}</Td>
                    <Td>
                      <Input
                        className={styles.cellInput}
                        value={draft.ib}
                        aria-label={`Initial balance for ${a.account_id}`}
                        placeholder="observed"
                        onChange={(e) => setDraft({ ib: e.target.value })}
                        data-testid={`acct-ib-${a.account_id}`}
                      />
                    </Td>
                    <Td>
                      <Input
                        className={styles.cellInput}
                        value={draft.dd}
                        aria-label={`Daily DD budget for ${a.account_id}`}
                        onChange={(e) => setDraft({ dd: e.target.value })}
                        data-testid={`acct-dd-${a.account_id}`}
                      />
                    </Td>
                    <Td align="right">
                      <Button
                        size="sm"
                        onClick={() => void saveAccount(a.account_id, a)}
                        busy={busy === `acct-${a.account_id}`}
                        data-testid={`acct-save-${a.account_id}`}
                      >
                        Save
                      </Button>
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
          title="Strategy templates"
          meta={
            <Badge tone={templateProblems.length > 0 ? "warn" : "neutral"}>
              {templateScan ? `${templateScan.loaded.length} loaded` : "—"}
            </Badge>
          }
          subtitle="Importing a strategy = dropping its folder in this directory, then rescanning."
        />
        <CardBody>
          <div className={styles.lib} data-testid="template-root">
            <p className={styles.libPath} title={templateScan?.root ?? ""}>
              {templateScan ? (templateScan.root_display ?? templateScan.root) : "waiting for the brain…"}
            </p>
            <p className={styles.warnHint}>
              Each template is a folder with <span className={styles.mono}>module.json</span>,{" "}
              <span className={styles.mono}>default_config.json</span> and{" "}
              <span className={styles.mono}>strategy.py</span>. Rescan rereads this folder in the
              running brain — no restart, no lost instances.
            </p>
            <div className={styles.libActions}>
              <Button
                onClick={() => void rescanTemplates()}
                busy={rescanning}
                data-testid="rescan-templates"
              >
                Rescan folder
              </Button>
            </div>
          </div>

          {templateProblems.length > 0 && (
            <div className={styles.warnRow} data-testid="template-problems">
              <p className={styles.warnTitle}>
                {templateProblems.length} strategy template
                {templateProblems.length === 1 ? "" : "s"} rejected
              </p>
              <ul className={styles.warnList}>
                {templateProblems.map((p) => (
                  <li key={p.folder}>
                    <span className={styles.mono}>{p.folder}</span> — {p.reason}
                  </li>
                ))}
              </ul>
              <p className={styles.warnHint}>
                The other templates keep working. Fix the folder or remove it, then rescan; the
                same reason is in the brain log.
              </p>
            </div>
          )}
        </CardBody>
      </Card>

      <Dialog
        open={spawnOpen}
        onOpenChange={setSpawnOpen}
        title="Spawn instance"
        description="One instance = one strategy on one account, with its own state and magic."
        size="lg"
        footer={
          <>
            <Button variant="ghost" onClick={() => setSpawnOpen(false)}>
              Cancel
            </Button>
            <Button
              variant="primary"
              onClick={() => void spawn()}
              busy={busy === "spawn"}
              disabled={!formStrategy || !formAccount}
              data-testid="spawn-submit"
            >
              Spawn
            </Button>
          </>
        }
      >
        <div className={styles.spawnForm} data-testid="spawn-form">
          <Field label="Strategy">
            {({ id }) => (
              <Select
                id={id}
                value={formStrategy}
                onChange={(e) => {
                  setFormStrategy(e.target.value);
                  setFormOverrides({});
                  setFormVariant("");
                }}
                data-testid="spawn-strategy"
              >
                <option value="">— select —</option>
                {strategies.map((s) => (
                  <option key={s.strategy_id} value={s.strategy_id}>
                    {s.strategy_id} (magic {s.magic_base}, {s.status})
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="Account">
            {({ id }) => (
              <Select
                id={id}
                value={formAccount}
                onChange={(e) => setFormAccount(e.target.value)}
                data-testid="spawn-account"
              >
                <option value="">— select —</option>
                {accounts.map((a) => (
                  <option key={a.account_id} value={a.account_id}>
                    {a.account_id} ({a.broker} {a.account_type})
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="Run tag" hint="Distinguishes two instances of the same strategy.">
            {({ id, describedBy }) => (
              <Input
                id={id}
                aria-describedby={describedBy}
                value={formRunTag}
                onChange={(e) => setFormRunTag(e.target.value)}
                data-testid="spawn-run-tag"
              />
            )}
          </Field>
          <div className={styles.checkRow}>
            <Checkbox
              label="Start it immediately"
              checked={formAutoStart}
              onChange={(e) => setFormAutoStart(e.target.checked)}
              data-testid="spawn-autostart"
            />
          </div>
        </div>

        {formStrategy && Object.keys(spawnBucketB).length > 0 && (
          <div className={styles.overrides} data-testid="spawn-overrides">
            <p className={styles.overridesTitle}>
              Config — pick a variant preset, then tweak individual knobs. Blank = template
              default.
            </p>
            {(() => {
              const variants =
                strategies.find((s) => s.strategy_id === formStrategy)?.variants ?? {};
              if (Object.keys(variants).length === 0) return null;
              return (
                <Field label="Variant">
                  {({ id }) => (
                    <Select
                      id={id}
                      value={formVariant}
                      onChange={(e) => selectVariant(formStrategy, e.target.value)}
                      data-testid="spawn-variant"
                    >
                      <option value="">— custom —</option>
                      {Object.keys(variants).map((name) => (
                        <option key={name} value={name}>
                          {name}
                        </option>
                      ))}
                    </Select>
                  )}
                </Field>
              );
            })()}
            <div className={styles.overridesGrid}>
              {Object.entries(spawnBucketB).map(([k, def]) => (
                <Field key={k} label={k} hint={`default: ${String(def)}`}>
                  {({ id, describedBy }) =>
                    typeof def === "boolean" ? (
                      <Select
                        id={id}
                        aria-describedby={describedBy}
                        value={formOverrides[k] ?? ""}
                        onChange={(e) =>
                          setFormOverrides({ ...formOverrides, [k]: e.target.value })
                        }
                        data-testid={`override-${k}`}
                      >
                        <option value="">default ({String(def)})</option>
                        <option value="true">true</option>
                        <option value="false">false</option>
                      </Select>
                    ) : (
                      <Input
                        id={id}
                        aria-describedby={describedBy}
                        value={formOverrides[k] ?? ""}
                        placeholder={String(def)}
                        onChange={(e) =>
                          setFormOverrides({ ...formOverrides, [k]: e.target.value })
                        }
                        data-testid={`override-${k}`}
                      />
                    )
                  }
                </Field>
              ))}
            </div>
          </div>
        )}
      </Dialog>

      <ConfirmDialog
        open={removing !== null}
        onOpenChange={(open) => !open && setRemoving(null)}
        title="Remove instance"
        description={
          removing
            ? `This stops ${removing}, deletes its folder and its database rows. Trades already journaled are kept.`
            : ""
        }
        confirmLabel="Remove instance"
        tone="danger"
        busy={actionBusy}
        onConfirm={() => removing && void despawnInstance(removing)}
      />
    </div>
  );
}

function fmtR(value: number): string {
  return `${value >= 0 ? "+" : ""}${value.toFixed(2)}R`;
}

function fmtUsd(value: number): string {
  return `${value >= 0 ? "+" : "-"}$${Math.abs(value).toFixed(0)}`;
}

/** Compact one-liner for the list row: trades · win-rate · cum-R · $ at 1%. */
function fmtStats(s: StatsRow): string {
  if (s.trade_count === 0) return "0 trades";
  const wr = (s.win_rate * 100).toFixed(0);
  return `${s.trade_count}t · ${wr}% · ${fmtR(s.cum_r)} · ${fmtUsd(s.normalized_pnl_usd)}`;
}
