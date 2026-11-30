import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { StrategyManagerPage } from "../src/pages/StrategyManagerPage";
import { Toasts } from "../src/components/Toasts";
import { useToastStore } from "../src/store/toastStore";

const IID = "dummy.9999.paper_demo1.run1";

type Call = { topic: string; payload: Record<string, unknown> };

function installMockDesk(commandResult: unknown, templateProblems: unknown[] = []): Call[] {
  const calls: Call[] = [];
  (globalThis as unknown as { window: { desk: unknown } }).window.desk = {
    busPublish: async () => ({ ok: true }),
    busSubscribe: async () => ({ ok: true }),
    busCall: async (topic: string, payload: Record<string, unknown> = {}) => {
      calls.push({ topic, payload });
      if (topic === "analytics.request.strategies_problems") {
        return { ok: true, result: { root: "/strategies", loaded: [], problems: templateProblems } };
      }
      if (topic === "analytics.request.instances_list") {
        return {
          ok: true,
          result: [
            {
              instance_id: IID,
              strategy_id: "dummy",
              account_id: "paper_demo1",
              run_tag: "run1",
              instance_path: "/tmp/inst",
              status: "running",
            },
          ],
        };
      }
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

function renderPage(): void {
  render(
    <MemoryRouter>
      <StrategyManagerPage />
      <Toasts />
    </MemoryRouter>
  );
}

describe("StrategyManagerPage instance actions", () => {
  afterEach(() => {
    cleanup();
    useToastStore.getState().clear();
    vi.restoreAllMocks();
  });

  it("pauses through the canonical pause_request topic and confirms with a toast", async () => {
    const calls = installMockDesk({ ok: true, result: { applied: true } });
    renderPage();

    await waitFor(() => expect(screen.getByTestId(`pause-${IID}`)).toBeEnabled());
    fireEvent.click(screen.getByTestId(`pause-${IID}`));

    await waitFor(() => {
      expect(calls.some((c) => c.topic === `strategy.pause_request.${IID}`)).toBe(true);
    });
    await waitFor(() => {
      expect(screen.getByText(`Instance ${IID} paused`)).toBeInTheDocument();
    });
  });

  it("shows the bus error instead of pretending a remove worked", async () => {
    installMockDesk({
      ok: false,
      error: { code: "no_subscriber", message: "no subscriber for 'strategy.despawn_request'" },
    });
    renderPage();

    await waitFor(() => expect(screen.getByTestId(`despawn-${IID}`)).toBeEnabled());
    fireEvent.click(screen.getByTestId(`despawn-${IID}`));
    fireEvent.click(await screen.findByRole("button", { name: "Remove instance" }));

    await waitFor(() => {
      expect(screen.getByText(`Instance ${IID} removed failed`)).toBeInTheDocument();
    });
    expect(
      screen.getByText(/no_subscriber: no subscriber for 'strategy\.despawn_request'/)
    ).toBeInTheDocument();
  });

  it("asks for confirmation before removing an instance", async () => {
    const calls = installMockDesk({ ok: true, result: { removed: true } });
    renderPage();

    await waitFor(() => expect(screen.getByTestId(`despawn-${IID}`)).toBeEnabled());
    fireEvent.click(screen.getByTestId(`despawn-${IID}`));

    // Nothing is sent until the operator confirms in the dialog.
    expect(screen.getByRole("dialog")).toHaveTextContent(/deletes its folder/i);
    expect(calls.some((c) => c.topic.startsWith("strategy.despawn_request"))).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => {
      expect(calls.some((c) => c.topic.startsWith("strategy.despawn_request"))).toBe(false);
    });
  });

  it("shows why a strategy template was rejected instead of hiding it", async () => {
    installMockDesk({ ok: true, result: {} }, [
      {
        folder: "long-ensemble-h4",
        path: "/strategies/long-ensemble-h4",
        strategy_id: null,
        reason:
          "default_config.json schema invalid: 1 errors: regime_filter — Extra inputs are not permitted",
        detail: "raw",
      },
    ]);
    renderPage();

    const banner = await screen.findByTestId("template-problems");
    expect(banner).toHaveTextContent("1 strategy template rejected");
    expect(banner).toHaveTextContent("long-ensemble-h4");
    expect(banner).toHaveTextContent("regime_filter");
  });

  it("rescans the templates folder through the brain and says what was added", async () => {
    const calls = installMockDesk({
      ok: true,
      result: {
        root: "/strategies",
        loaded: ["dummy"],
        added: ["dummy"],
        removed: [],
        problems: [],
      },
    });
    renderPage();

    fireEvent.click(await screen.findByTestId("rescan-templates"));

    await waitFor(() => {
      expect(calls.some((c) => c.topic === "strategy.rescan_templates")).toBe(true);
    });
    await waitFor(() => {
      expect(screen.getByText("1 new template ready to spawn")).toBeInTheDocument();
    });
  });
});
