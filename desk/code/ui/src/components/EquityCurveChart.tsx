// EquityCurveChart — equity (+ balance reference) over time for one account.
//
// Fed by the analytics `equity_curve` query (a list of snapshots). Presentational
// only: the parent fetches + passes `points`. Uses recharts (dark-theme tuned).

import {
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import styles from "./EquityCurveChart.module.css";

export interface EquityPoint {
  ts_utc: string;
  equity: number;
  balance: number;
}

interface Props {
  points: EquityPoint[];
  /** Static total-DD floor (configured initial_balance), drawn as a reference. */
  floor?: number | null;
}

function fmtTime(t: number): string {
  const d = new Date(t);
  const pad = (n: number) => n.toString().padStart(2, "0");
  return `${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

function fmtUsd(n: number): string {
  return `$${Math.round(n).toLocaleString("en-US")}`;
}

export function EquityCurveChart({ points, floor }: Props): JSX.Element {
  if (points.length === 0) {
    return <p className={styles.empty} data-testid="equity-chart-empty">No equity history yet.</p>;
  }

  const data = points.map((p) => ({
    t: new Date(p.ts_utc).getTime(),
    equity: p.equity,
    balance: p.balance,
  }));

  return (
    <div className={styles.wrap} data-testid="equity-chart">
      <ResponsiveContainer width="100%" height={220}>
        <LineChart data={data} margin={{ top: 8, right: 12, bottom: 4, left: 4 }}>
          <CartesianGrid stroke="#2a2a2a" strokeDasharray="3 3" />
          <XAxis
            dataKey="t"
            type="number"
            domain={["dataMin", "dataMax"]}
            scale="time"
            tickFormatter={fmtTime}
            tick={{ fill: "#888", fontSize: 11 }}
            stroke="#444"
          />
          <YAxis
            domain={["auto", "auto"]}
            tickFormatter={fmtUsd}
            tick={{ fill: "#888", fontSize: 11 }}
            stroke="#444"
            width={70}
          />
          <Tooltip
            contentStyle={{ background: "#1a1a1a", border: "1px solid #333", fontSize: 12 }}
            labelFormatter={(t) => fmtTime(t as number)}
            formatter={(v: number, name) => [fmtUsd(v), name]}
          />
          {typeof floor === "number" && floor > 0 && (
            <Line
              type="monotone"
              dataKey={() => floor}
              name="DD floor"
              stroke="#a33"
              strokeDasharray="6 3"
              dot={false}
              isAnimationActive={false}
            />
          )}
          <Line
            type="monotone"
            dataKey="balance"
            name="balance"
            stroke="#777"
            strokeDasharray="4 2"
            dot={false}
            isAnimationActive={false}
          />
          <Line
            type="monotone"
            dataKey="equity"
            name="equity"
            stroke="#3fb950"
            strokeWidth={2}
            dot={false}
            isAnimationActive={false}
          />
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}
