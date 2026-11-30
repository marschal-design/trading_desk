import type { ReactNode } from "react";
import styles from "./Stat.module.css";

type Tone = "neutral" | "ok" | "warn" | "danger";

interface StatProps {
  label: string;
  value: ReactNode;
  /** Secondary text under the value (e.g. "of $100,000"). */
  hint?: ReactNode;
  tone?: Tone;
  /** Signed values get an explicit + and a semantic colour. */
  trend?: "up" | "down" | null;
}

export function Stat({ label, value, hint, tone = "neutral", trend = null }: StatProps): JSX.Element {
  const valueTone =
    trend === "up" ? styles.ok : trend === "down" ? styles.danger : styles[tone];
  return (
    <div className={styles.stat}>
      <p className={styles.label}>{label}</p>
      <p className={[styles.value, valueTone].join(" ")}>{value}</p>
      {hint !== undefined && <p className={styles.hint}>{hint}</p>}
    </div>
  );
}

export function StatRow({ children }: { children: ReactNode }): JSX.Element {
  return <div className={styles.row}>{children}</div>;
}
