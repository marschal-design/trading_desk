// Accounts (Management) — platform health + credentials.
//
// The kill switch lives on Overview (next to the positions it affects) and the
// crisis strip lives in the app shell, so this page is deliberately calm: what is
// the bus doing, which modules are alive, and where do credentials live.

import { useState } from "react";
import { busCall, busRestart } from "../ipc/client";
import { CredentialSection } from "../components/CredentialSection";
import { LED, type LedState } from "../components/LED";
import { KNOWN_MODULES, resolveModuleName } from "../lib/topics";
import { useBusStore } from "../store/busStore";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { Card, CardBody, CardHeader } from "../ui/Card";
import { PageHeader } from "../ui/PageHeader";
import { Table, Td, Th } from "../ui/Table";
import styles from "./ManagementPage.module.css";

const HEARTBEAT_STALE_MS = 60_000;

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

function fmtTime(ts: number | null): string {
  if (ts === null) return "never";
  const diff = Math.floor((Date.now() - ts) / 1000);
  if (diff < 60) return `${diff}s ago`;
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  return `${Math.floor(diff / 3600)}h ago`;
}

export function ManagementPage(): JSX.Element {
  const modules = useBusStore((s) => s.modules);
  const crisisActive = useBusStore((s) => s.crisisActive);
  const busStatus = useBusStore((s) => s.busStatus);
  const [busy, setBusy] = useState<string | null>(null);
  const [busMsg, setBusMsg] = useState<string | null>(null);

  async function restartModule(name: string): Promise<void> {
    setBusy(name);
    setBusMsg(null);
    try {
      const r = await busCall(`winglet.${name}.restart`, { source: "ui-management-tab" });
      setBusMsg(
        r.ok
          ? `${name} restarted`
          : `${name}: ${r.error?.message ?? r.error?.code ?? "restart failed"}`
      );
    } finally {
      setBusy(null);
    }
  }

  async function restartBus(): Promise<void> {
    setBusy("bus");
    setBusMsg(null);
    try {
      const r = await busRestart();
      const label: Record<string, string> = {
        brain: "brain spawning",
        setup: "setup wizard launching — a window should open",
        run_ui: "run_ui.ps1 launching — brain + UI",
        reconnect: "bridge re-opened (bus was already running)",
        none: "nothing to spawn — start the brain via run_ui.ps1 manually",
      };
      const base = label[r.action] ?? "bus restart";
      setBusMsg(
        r.ready ? `${base} · bus ready (${r.waitedMs}ms)` : `${base} · ${r.detail ?? "bus not ready"}`
      );
    } finally {
      setBusy(null);
    }
  }

  const online = KNOWN_MODULES.filter(
    (name) => modules[resolveModuleName(name, Object.keys(modules)) ?? ""]?.online === true
  ).length;

  return (
    <div className={styles.page}>
      <PageHeader
        title="Accounts"
        description="Broker credentials and platform health. Trading controls live on Overview and Strategies."
      />

      {crisisActive && (
        <div className={styles.crisisRow} role="alert" data-testid="management-crisis-banner">
          <strong>Crisis lock active.</strong> Trading is halted; use Resume in the sidebar when the
          situation is resolved.
        </div>
      )}

      <Card>
        <CardHeader
          title="Connection"
          meta={
            <Badge
              tone={
                busStatus === "connected" ? "ok" : busStatus === "reconnecting" ? "warn" : "danger"
              }
              dot
            >
              {busStatus}
            </Badge>
          }
          subtitle="The cockpit talks to the brain over a local WebSocket; this is that link."
        />
        <CardBody>
          <div className={styles.busRow}>
            <Button onClick={() => void restartBus()} busy={busy === "bus"} data-testid="restart-bus">
              (Re)start bus
            </Button>
            {busMsg && (
              <span className={styles.busHint} role="status">
                {busMsg}
              </span>
            )}
          </div>
        </CardBody>
      </Card>

      <CredentialSection />

      <Card flush>
        <CardHeader
          title="Modules"
          meta={
            <Badge
              tone={online === KNOWN_MODULES.length ? "ok" : online > 0 ? "warn" : "danger"}
              dot
            >
              {online}/{KNOWN_MODULES.length} online
            </Badge>
          }
          subtitle="Every winglet on the bus, with its last heartbeat and current state."
        />
        <Table dense label="Modules">
          <thead>
            <tr>
              <Th>Status</Th>
              <Th>Name</Th>
              <Th>Last heartbeat</Th>
              <Th>State</Th>
              <Th align="right">Actions</Th>
            </tr>
          </thead>
          <tbody>
            {KNOWN_MODULES.map((name) => {
              const matched = resolveModuleName(name, Object.keys(modules));
              const m = matched ? modules[matched] : undefined;
              return (
                <tr key={name}>
                  <Td>
                    <LED state={ledState(m)} />
                  </Td>
                  <Td className={styles.moduleName}>{name}</Td>
                  <Td className={styles.muted}>{fmtTime(m?.lastHeartbeatTs ?? null)}</Td>
                  <Td className={styles.muted}>{m?.lastState ?? "—"}</Td>
                  <Td align="right">
                    <Button
                      size="sm"
                      onClick={() => void restartModule(name)}
                      busy={busy === name}
                      data-testid={`restart-${name}`}
                    >
                      Restart
                    </Button>
                  </Td>
                </tr>
              );
            })}
          </tbody>
        </Table>
      </Card>
    </div>
  );
}
