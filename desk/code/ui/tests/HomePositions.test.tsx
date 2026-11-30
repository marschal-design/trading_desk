import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { HomePage } from "../src/pages/HomePage";
import { Toasts } from "../src/components/Toasts";
import { useBusStore, type AccountState } from "../src/store/busStore";
import { useToastStore } from "../src/store/toastStore";

const IID = "dummy.9999.paper_demo1.run1";
const TICKET = 1000;

type Call = { topic: string; payload: Record<string, unknown> };

function installMockDesk(commandResult: unknown): Call[] {
  const calls: Call[] = [];
  (globalThis as unknown as { window: { desk: unknown } }).window.desk = {
    busPublish: async () => ({ ok: true }),
    busSubscribe: async () => ({ ok: true }),
    busCall: async (topic: string, payload: Record<string, unknown> = {}) => {
      calls.push({ topic, payload });
      if (topic.startsWith("analytics.request.")) return { ok: true, result: [] };
      return commandResult;
    },
    busRestart: async () => ({ ok: true, action: "reconnect", ready: true, waitedMs: 0 }),
    onBusEvent: () => () => undefined,
    onBusStatus: () => () => undefined,
    getBusStatus: async () => "connected",
  };
  return calls;
}

function seedOpenPosition(): void {
  const snapshot: AccountState = {
    accountId: "paper_1",
    ts: new Date().toISOString(),
    balance: 100_000,
    equity: 100_050,
    floatingPnlUsd: 50,
    ddTodayPct: 0,
    ddTotalPct: 0,
    initialBalance: 100_000,
    peakEquityAllTime: 100_050,
    openPositionsCount: 1,
    openPositionsLots: 0.1,
    margin: 0,
    freeMargin: 100_050,
    marginLevelPct: 0,
    openPositions: [
      {
        accountId: "paper_1",
        instanceId: IID,
        ticket: TICKET,
        instrument: "AUDUSD",
        direction: "long",
        lots: 0.1,
        entryPrice: 0.65,
        currentPrice: 0.6505,
        stopPrice: 0.649,
        targetPrice: 0.652,
        unrealizedPnlUsd: 50,
        currentR: 0.5,
        pctToSl: 50,
        pctToTp: 25,
      },
    ],
  };
  useBusStore.setState({ accountStates: { paper_1: snapshot } });
}

function renderPage(): void {
  render(
    <MemoryRouter>
      <HomePage />
      <Toasts />
    </MemoryRouter>
  );
}

describe("HomePage position actions", () => {
  afterEach(() => {
    cleanup();
    useToastStore.getState().clear();
    useBusStore.setState({ accountStates: {} });
    vi.restoreAllMocks();
  });

  it("asks for confirmation before a partial close, then sends it as a fraction", async () => {
    const calls = installMockDesk({ ok: true, result: { queued: true } });
    seedOpenPosition();
    renderPage();

    await waitFor(() => expect(screen.getByTestId(`pos-partial-${TICKET}`)).toBeEnabled());
    fireEvent.change(screen.getByTestId(`pos-frac-${TICKET}`), {
      target: { value: "25" },
    });
    fireEvent.click(screen.getByTestId(`pos-partial-${TICKET}`));

    // Nothing is sent until the operator confirms in the dialog.
    expect(calls.some((c) => c.topic === `strategy.close_request.${IID}`)).toBe(false);
    const confirmButton = await screen.findByRole("button", { name: "Close portion" });
    expect(screen.getByRole("dialog")).toHaveTextContent("25%");

    fireEvent.click(confirmButton);
    await waitFor(() => {
      const call = calls.find((c) => c.topic === `strategy.close_request.${IID}`);
      expect(call).toBeTruthy();
      expect(call!.payload.fraction).toBe(0.25);
      expect(call!.payload.ticket).toBe(TICKET);
    });
  });

  it("applies a manual SL/TP pair through modify_request", async () => {
    const calls = installMockDesk({ ok: true, result: { queued: true } });
    seedOpenPosition();
    renderPage();

    await waitFor(() => expect(screen.getByTestId(`pos-levels-${TICKET}`)).toBeEnabled());
    fireEvent.change(screen.getByTestId(`pos-sl-${TICKET}`), {
      target: { value: "0.6485" },
    });
    fireEvent.change(screen.getByTestId(`pos-tp-${TICKET}`), {
      target: { value: "0.6540" },
    });
    fireEvent.click(screen.getByTestId(`pos-levels-${TICKET}`));

    await waitFor(() => {
      const call = calls.find((c) => c.topic === `strategy.modify_request.${IID}`);
      expect(call).toBeTruthy();
      expect(call!.payload.stop_price).toBe(0.6485);
      expect(call!.payload.target_price).toBe(0.654);
    });
  });

  it("refuses a stop on the wrong side of the entry instead of firing it", async () => {
    const calls = installMockDesk({ ok: true, result: { queued: true } });
    seedOpenPosition();
    renderPage();

    await waitFor(() => expect(screen.getByTestId(`pos-levels-${TICKET}`)).toBeEnabled());
    fireEvent.change(screen.getByTestId(`pos-sl-${TICKET}`), {
      target: { value: "0.6600" },
    });
    fireEvent.click(screen.getByTestId(`pos-levels-${TICKET}`));

    await waitFor(() => {
      expect(screen.getByText(/wrong side of the entry/)).toBeInTheDocument();
    });
    expect(calls.some((c) => c.topic === `strategy.modify_request.${IID}`)).toBe(false);
  });
});
