import { afterEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { AnalyticsPage } from "../src/pages/AnalyticsPage";

type Handler = (e: { topic: string; payload: Record<string, unknown> }) => void;

interface MockOpts {
  paperStats?: unknown[];
  demoStats?: unknown[];
  liveStats?: unknown[];
  strategies?: unknown[];
  instances?: unknown[];
  accounts?: unknown[];
  equity?: unknown[];
  caps?: unknown;
  health?: unknown;
  trades?: unknown[];
  correlations?: unknown[];
}

// A trade ~3 months ago so R/month computes (not "building").
const OLD = new Date(Date.now() - 1000 * 60 * 60 * 24 * 90).toISOString();

function installMock(opts: MockOpts = {}): { handlers: Handler[] } {
  const handlers: Handler[] = [];
  const paperStats = opts.paperStats ?? [];
  const demoStats = opts.demoStats ?? [];
  const liveStats = opts.liveStats ?? [];
  const strategies = opts.strategies ?? [];
  const instances = opts.instances ?? [];
  const accounts = opts.accounts ?? [];
  const equity = opts.equity ?? [];
  const caps = opts.caps ?? null;
  const health = opts.health ?? null;
  const trades = opts.trades ?? [];
  const correlations = opts.correlations ?? [];

  (globalThis as unknown as { window: { desk: unknown } }).window.desk = {
    busPublish: async () => ({ ok: true }),
    busSubscribe: async () => ({ ok: true }),
    busCall: async (topic: string, payload: Record<string, unknown>) => {
      const m = /^analytics\.request\.([a-z_]+)$/.exec(topic);
      if (!m) return { ok: true, result: null };
      const query = m[1];
      let result: unknown;
      if (query === "instance_stats") {
        result =
          payload?.account_type === "demo"
            ? demoStats
            : payload?.account_type === "live"
              ? liveStats
              : paperStats;
      } else if (query === "strategies_list") result = strategies;
      else if (query === "instances_list") result = instances;
      else if (query === "accounts_list") result = accounts;
      else if (query === "equity_curve") result = equity;
      else if (query === "compliance_caps") result = caps;
      else if (query === "account_health") result = health;
      else if (query === "trades_for_account") result = trades;
      else if (query === "instance_correlations")
        result = payload?.account_type === "paper" ? correlations : [];
      else result = null;
      return { ok: true, result };
    },
    onBusEvent: (h: Handler) => {
      handlers.push(h);
      return () => {
        const i = handlers.indexOf(h);
        if (i >= 0) handlers.splice(i, 1);
      };
    },
  };
  return { handlers };
}

const BTC_STRATEGY = {
  strategy_id: "v2-btc",
  name: "v2-btc-simpel",
  baseline: {
    baseline_per_mo_pct: 0.96,
    baseline_total_r: 23.27,
    baseline_n_trades: 47,
    baseline_win_rate_pct: 48.9,
    baseline_variant: "V10",
  },
};

function statRow(over: Record<string, unknown>): Record<string, unknown> {
  return {
    instance_id: "v2-btc.18011.demo5.V11",
    strategy_id: "v2-btc",
    account_id: "demo5",
    account_type: "paper",
    trade_count: 8,
    wins: 4,
    losses: 4,
    win_rate: 0.5,
    avg_r: 0.45,
    cum_r: 3.6,
    best_r: 2.0,
    worst_r: -1.0,
    max_drawdown_r: 1.5,
    total_pnl_usd: 3600,
    normalized_pnl_usd: 3600,
    first_trade_time: OLD,
    last_trade_time: OLD,
    ...over,
  };
}

function renderPage(): void {
  render(
    <MemoryRouter>
      <AnalyticsPage />
    </MemoryRouter>
  );
}

describe("AnalyticsPage", () => {
  afterEach(() => cleanup());

  it("renders title, the describe-not-prescribe principle, and the view toggle", () => {
    installMock();
    renderPage();
    expect(screen.getByText("Analytics")).toBeInTheDocument();
    expect(screen.getByTestId("principle-note").textContent).toContain("describes");
    expect(screen.getByTestId("view-labels")).toBeInTheDocument();
    expect(screen.getByTestId("view-numbers")).toBeInTheDocument();
  });

  it("renders a strategy rollup + instance row with an 'on track' status chip", async () => {
    installMock({
      paperStats: [statRow({})],
      strategies: [BTC_STRATEGY],
    });
    renderPage();
    await waitFor(() => {
      expect(screen.getByTestId("strat-v2-btc")).toBeInTheDocument();
    });
    // avg_r 0.45 vs research avg 23.27/47≈0.495; 0.45 >= 0.7×0.495 → on track
    const chip = await screen.findByTestId("status-v2-btc.18011.demo5.V11");
    expect(chip.textContent).toBe("on track");
  });

  it("flags low sample below the threshold regardless of performance", async () => {
    installMock({
      paperStats: [statRow({ trade_count: 2, cum_r: 5.0, avg_r: 2.5 })],
      strategies: [BTC_STRATEGY],
    });
    renderPage();
    const chip = await screen.findByTestId("status-v2-btc.18011.demo5.V11");
    expect(chip.textContent).toBe("low sample");
  });

  it("shows 'not feasible right now' when live avg R is non-positive", async () => {
    installMock({
      paperStats: [statRow({ avg_r: -0.3, cum_r: -2.4 })],
      strategies: [BTC_STRATEGY],
    });
    renderPage();
    const chip = await screen.findByTestId("status-v2-btc.18011.demo5.V11");
    expect(chip.textContent).toBe("not feasible right now");
  });

  it("switches to raw numbers (delta vs reference) when toggled", async () => {
    installMock({
      paperStats: [statRow({})],
      strategies: [BTC_STRATEGY],
    });
    renderPage();
    await waitFor(() => screen.getByTestId("status-v2-btc.18011.demo5.V11"));
    fireEvent.click(screen.getByTestId("view-numbers"));
    const delta = await screen.findByTestId("delta-v2-btc.18011.demo5.V11");
    expect(delta.textContent).toContain("vs");
  });

  it("renders the per-config max drawdown in R", async () => {
    installMock({
      paperStats: [statRow({ max_drawdown_r: 1.5 })],
      strategies: [BTC_STRATEGY],
    });
    renderPage();
    const row = await screen.findByTestId("inst-v2-btc.18011.demo5.V11");
    expect(row.textContent).toContain("-1.50R");
  });

  it("shows demo daily/total DD and a computed bust floor (not the initial balance)", async () => {
    installMock({
      demoStats: [statRow({ account_type: "demo" })],
      strategies: [BTC_STRATEGY],
      accounts: [{ account_id: "demo5", account_type: "demo", initial_balance_usd: 100000 }],
      caps: {
        daily_dd_threshold_pct: 4.5,
        total_dd_threshold_pct: 10.0,
        total_dd_anchor: "initial_balance",
        risk_base_usd: 100000,
      },
      health: {
        equity: 98500,
        balance: 99000,
        dd_today_pct: 1.5,
        dd_total_pct: 1.5,
        peak_equity_all_time: 100000,
        open_positions_count: 0,
      },
    });
    renderPage();
    const hdr = await screen.findByTestId("health-demo5");
    expect(hdr.textContent).toContain("daily DD 1.50%");
    expect(hdr.textContent).toContain("total DD 1.50%");
    // floor = 100000 × (1 − 10%) = 90,000 — NOT the 100k initial balance.
    expect(hdr.textContent).toContain("$90,000");
  });

  it("renders the trade-history section from trades_for_account", async () => {
    installMock({
      strategies: [BTC_STRATEGY],
      accounts: [{ account_id: "demo5", account_type: "demo", initial_balance_usd: 100000 }],
      trades: [
        {
          trade_id: "t1", instance_id: "v2-btc.18011.demo5.V11", account_id: "demo5",
          instrument: "BTCUSD", direction: "long", entry_time: OLD, entry_price: 67000,
          exit_time: OLD, exit_price: 67400, exit_reason: "tp_hit", r_multiple: 2.0,
          pnl_usd: 200, status: "closed",
        },
      ],
    });
    renderPage();
    const row = await screen.findByTestId("trade-t1");
    expect(row.textContent).toContain("BTCUSD");
    expect(row.textContent).toContain("tp_hit");
    expect(row.textContent).toContain("+2.00R");
  });

  it("renders a HIGH correlation pair in the correlation section", async () => {
    installMock({
      strategies: [BTC_STRATEGY],
      accounts: [{ account_id: "demo5", account_type: "paper", initial_balance_usd: null }],
      correlations: [
        {
          instance_a: "v2-btc.18011.demo5.V10", instance_b: "v2-btc.18011.demo5.V11",
          corr: 0.93, tier: "high", n_overlap: 22,
        },
      ],
    });
    renderPage();
    const row = await screen.findByTestId("corr-v2-btc.18011.demo5.V10|v2-btc.18011.demo5.V11");
    expect(row.textContent).toContain("0.93");
    expect(row.textContent).toContain("high");
  });

  it("shows the low-overlap honesty note when no correlations", async () => {
    installMock({ strategies: [BTC_STRATEGY], correlations: [] });
    renderPage();
    expect(await screen.findByTestId("corr-empty")).toBeInTheDocument();
  });

  it("shows spawned-but-untraded instances as low sample", async () => {
    installMock({
      paperStats: [],
      strategies: [BTC_STRATEGY],
      instances: [
        {
          instance_id: "v2-btc.18011.paper1.V13",
          strategy_id: "v2-btc",
          account_id: "paper1",
          status: "running",
        },
      ],
      accounts: [{ account_id: "paper1", account_type: "paper", initial_balance_usd: null }],
    });
    renderPage();
    await waitFor(() => {
      expect(screen.getByTestId("idle-v2-btc.18011.paper1.V13")).toBeInTheDocument();
    });
  });

  it("has a Live scorecard so funded accounts are not invisible", async () => {
    installMock({
      liveStats: [
        statRow({
          instance_id: "v2-btc.18011.live1.L1",
          account_id: "live1",
          account_type: "live",
        }),
      ],
      strategies: [BTC_STRATEGY],
      accounts: [{ account_id: "live1", account_type: "live", initial_balance_usd: 5000 }],
    });
    renderPage();
    const live = await screen.findByTestId("scorecard-live");
    await waitFor(() => expect(live.textContent).toContain("v2-btc"));
    expect(screen.getByText("Live — real money")).toBeInTheDocument();
  });

  it("empty paper scorecard names the next step and the template count", async () => {
    installMock({ strategies: [BTC_STRATEGY] });
    renderPage();
    const card = await screen.findByTestId("scorecard-paper");
    expect(card.textContent).toContain("1 strategy template is registered");
  });
});
