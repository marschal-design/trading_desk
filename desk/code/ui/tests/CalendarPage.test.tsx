import { afterEach, describe, expect, it } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { CalendarPage } from "../src/pages/CalendarPage";

type Handler = (e: { topic: string; payload: Record<string, unknown> }) => void;

interface MockDesk {
  publishCalls: { topic: string; payload: unknown }[];
  emit: (topic: string, payload: Record<string, unknown>) => void;
}

function installMockDesk(eventsResult: unknown[]): MockDesk {
  const calls: { topic: string; payload: unknown }[] = [];
  const handlers: Handler[] = [];

  (globalThis as unknown as { window: { desk: unknown } }).window.desk = {
    busPublish: async (topic: string, payload: unknown) => {
      calls.push({ topic, payload });
      return { ok: true };
    },
    busSubscribe: async () => ({ ok: true }),
    busCall: async (topic: string, payload: unknown) => {
      calls.push({ topic, payload });
      if (topic === "news.request.events") {
        return { ok: true, result: eventsResult };
      }
      return { ok: false, error: { code: "no_mock", message: `no mock for ${topic}` } };
    },
    onBusEvent: (h: Handler) => {
      handlers.push(h);
      return () => {
        const i = handlers.indexOf(h);
        if (i >= 0) handlers.splice(i, 1);
      };
    },
  };

  return {
    publishCalls: calls,
    emit: (topic, payload) => handlers.forEach((h) => h({ topic, payload })),
  };
}

const sampleEvents = [
  {
    ts_utc: "2026-05-13T13:30:00.000Z",
    title: "NFP",
    instrument_raw: "USD",
    impact: "high",
    restriction: true,
    event_type: "normal",
    forecast: "180K",
    previous: "175K",
    actual: "190K",
  },
  {
    ts_utc: "2026-05-14T09:00:00.000Z",
    title: "EU Trade Balance",
    instrument_raw: "EUR",
    impact: "medium",
    restriction: false,
    event_type: "normal",
    forecast: null,
    previous: "20B",
    actual: null,
  },
  {
    ts_utc: "2026-05-15T03:00:00.000Z",
    title: "BoJ Rate",
    instrument_raw: "JPY",
    impact: "high",
    restriction: true,
    event_type: "normal",
    forecast: "0.1%",
    previous: "0.1%",
    actual: null,
  },
];

function renderPage(): void {
  render(
    <MemoryRouter>
      <CalendarPage />
    </MemoryRouter>
  );
}

describe("CalendarPage", () => {
  afterEach(() => {
    cleanup();
  });

  it("renders title + refresh button", () => {
    installMockDesk([]);
    renderPage();
    expect(screen.getByText("Calendar")).toBeInTheDocument();
    expect(screen.getByTestId("refresh-btn")).toBeInTheDocument();
  });

  it("queries news.request.events on mount and renders rows", async () => {
    const mock = installMockDesk(sampleEvents);
    renderPage();

    await waitFor(() => {
      const topics = mock.publishCalls.map((c) => c.topic);
      expect(topics.some((t) => t.startsWith("news.request.events"))).toBe(true);
    });

    await waitFor(() => {
      expect(screen.getByText("NFP")).toBeInTheDocument();
      expect(screen.getByText("EU Trade Balance")).toBeInTheDocument();
      expect(screen.getByText("BoJ Rate")).toBeInTheDocument();
    });
  });

  it("highlights restricted rows with restrictedRow class", async () => {
    installMockDesk(sampleEvents);
    renderPage();

    await waitFor(() => {
      expect(screen.getByTestId("event-row-0")).toBeInTheDocument();
    });

    const rows = screen.getAllByTestId(/^event-row-/);
    const restrictedRow = rows.find((r) => r.textContent?.includes("NFP"));
    const normalRow = rows.find((r) => r.textContent?.includes("EU Trade Balance"));
    expect(restrictedRow?.className).toMatch(/restrictedRow/);
    expect(normalRow?.className ?? "").not.toMatch(/restrictedRow/);
  });

  it("filters by instrument", async () => {
    installMockDesk(sampleEvents);
    renderPage();

    await waitFor(() => {
      expect(screen.getByText("NFP")).toBeInTheDocument();
    });

    fireEvent.change(screen.getByTestId("filter-instrument"), {
      target: { value: "USD" },
    });

    await waitFor(() => {
      expect(screen.queryByText("EU Trade Balance")).toBeNull();
      expect(screen.queryByText("BoJ Rate")).toBeNull();
      expect(screen.getByText("NFP")).toBeInTheDocument();
    });
  });

  it("filters restricted-only via checkbox", async () => {
    installMockDesk(sampleEvents);
    renderPage();

    await waitFor(() => {
      expect(screen.getByText("EU Trade Balance")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("filter-restricted"));

    await waitFor(() => {
      expect(screen.queryByText("EU Trade Balance")).toBeNull();
      expect(screen.getByText("NFP")).toBeInTheDocument();
      expect(screen.getByText("BoJ Rate")).toBeInTheDocument();
    });
  });

  it("refetches when news.refreshed event arrives", async () => {
    const mock = installMockDesk(sampleEvents);
    renderPage();

    // Wait for initial query
    await waitFor(() => {
      expect(
        mock.publishCalls.filter((c) => c.topic.startsWith("news.request.events"))
          .length
      ).toBeGreaterThanOrEqual(1);
    });
    const initial = mock.publishCalls.length;

    act(() => {
      mock.emit("news.refreshed", { n_new: 2, n_updated: 0 });
    });

    await waitFor(() => {
      expect(mock.publishCalls.length).toBeGreaterThan(initial);
    });
  });

  it("shows empty state when no events", async () => {
    installMockDesk([]);
    renderPage();

    await waitFor(() => {
      expect(screen.getByText("no events in window")).toBeInTheDocument();
    });
  });
});
