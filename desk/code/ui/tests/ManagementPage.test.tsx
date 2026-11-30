import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ManagementPage } from "../src/pages/ManagementPage";
import { useBusStore } from "../src/store/busStore";

type RestartResult = {
  ok: boolean;
  action: string;
  ready: boolean;
  waitedMs: number;
  detail?: string;
};

function installMockDesk(options: {
  moduleResult?: unknown;
  restart?: RestartResult;
}): { calls: string[] } {
  const calls: string[] = [];
  (globalThis as unknown as { window: { desk: unknown } }).window.desk = {
    busPublish: async () => ({ ok: true }),
    busSubscribe: async () => ({ ok: true }),
    busCall: async (topic: string) => {
      calls.push(topic);
      if (topic.startsWith("analytics.request.")) return { ok: true, result: [] };
      return options.moduleResult ?? { ok: true, result: { restarted: true } };
    },
    busRestart: async () =>
      options.restart ?? { ok: true, action: "reconnect", ready: true, waitedMs: 5 },
    onBusEvent: () => () => undefined,
    onBusStatus: () => () => undefined,
    getBusStatus: async () => "connected",
  };
  return { calls };
}

function renderPage(): void {
  render(
    <MemoryRouter>
      <ManagementPage />
    </MemoryRouter>
  );
}

describe("ManagementPage actions", () => {
  afterEach(() => {
    cleanup();
    useBusStore.setState({ modules: {}, crisisActive: false, busStatus: "connected" });
    vi.restoreAllMocks();
  });

  it("shows the brain's real answer instead of claiming a module restarted", async () => {
    installMockDesk({
      moduleResult: {
        ok: false,
        error: {
          code: "bad_request",
          message:
            "logging-module cannot be restarted in-process; restart the brain " +
            "(Management -> (Re)start bus)",
        },
      },
    });
    renderPage();

    fireEvent.click(screen.getByTestId("restart-logging-module"));

    await waitFor(() => {
      expect(screen.getByText(/cannot be restarted in-process/)).toBeInTheDocument();
    });
  });

  it("reports a bus restart only when the bus is actually ready", async () => {
    installMockDesk({
      restart: { ok: true, action: "brain", ready: false, waitedMs: 60000, detail: "not listening yet" },
    });
    renderPage();

    fireEvent.click(screen.getByTestId("restart-bus"));

    await waitFor(() => {
      expect(screen.getByText(/brain spawning · not listening yet/)).toBeInTheDocument();
    });
  });

  it("confirms when the bridge reconnected to an already running bus", async () => {
    installMockDesk({
      restart: { ok: true, action: "reconnect", ready: true, waitedMs: 42 },
    });
    renderPage();

    fireEvent.click(screen.getByTestId("restart-bus"));

    await waitFor(() => {
      expect(screen.getByText(/bus ready \(42ms\)/)).toBeInTheDocument();
    });
  });
});
