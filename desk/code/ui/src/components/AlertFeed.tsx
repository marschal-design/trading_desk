// AlertFeed — reviewable list of operator alerts (notify.send), newest first.
//
// Reads the busStore `alerts` slice (fed by the raw notify.send topic — the
// canonical alert source published in every brain, so gatekeeper alerts
// (sizing rejects, open-risk blocks, DD near/hit) always surface here, not
// just as transient toasts (feedback_alerts_not_logs).

import { useBusStore } from "../store/busStore";
import { Badge, type BadgeTone } from "../ui/Badge";
import { Card, CardHeader } from "../ui/Card";
import { EmptyState } from "../ui/EmptyState";
import styles from "./AlertFeed.module.css";

function severityTone(severity: string): BadgeTone {
  const s = (severity || "").toLowerCase();
  if (s === "critical" || s === "error") return "danger";
  if (s === "warning" || s === "warn") return "warn";
  return "info";
}

function fmtTime(ts: number): string {
  if (!ts || Number.isNaN(ts)) return "—";
  const d = new Date(ts);
  const pad = (n: number) => n.toString().padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

const MAX_SHOWN = 50;

export function AlertFeed(): JSX.Element {
  const alerts = useBusStore((s) => s.alerts);

  return (
    <div data-testid="alert-feed">
      <Card flush>
        <CardHeader
          title="Alerts"
          meta={<Badge tone={alerts.length > 0 ? "warn" : "neutral"}>{alerts.length}</Badge>}
          subtitle="Gatekeeper and risk messages, kept until the session ends."
        />
        {alerts.length === 0 ? (
          <EmptyState
            title="No alerts"
            description="Sizing rejects, drawdown warnings and news blocks land here."
            compact
          />
        ) : (
          <ul className={styles.list}>
            {alerts.slice(0, MAX_SHOWN).map((a, i) => (
              <li key={`${a.ts}-${i}`} className={styles.item} data-testid="alert-item">
                <div className={styles.head}>
                  <Badge tone={severityTone(a.severity)}>{a.severity || "info"}</Badge>
                  <span className={styles.time}>{fmtTime(a.ts)}</span>
                  <span className={styles.alertTitle}>{a.title || "(untitled)"}</span>
                </div>
                {a.body && <p className={styles.body}>{a.body}</p>}
                {a.source && <span className={styles.source}>{a.source}</span>}
              </li>
            ))}
          </ul>
        )}
      </Card>
    </div>
  );
}
