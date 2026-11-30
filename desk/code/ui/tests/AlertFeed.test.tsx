import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { AlertFeed } from "../src/components/AlertFeed";
import { useBusStore } from "../src/store/busStore";

function resetStore(): void {
  useBusStore.setState({
    modules: {},
    logLines: [],
    accountStates: {},
    alerts: [],
    crisisActive: false,
    crisisMode: null,
  });
}

describe("AlertFeed", () => {
  beforeEach(resetStore);
  afterEach(cleanup);

  it("shows empty state with no alerts", () => {
    render(<AlertFeed />);
    expect(screen.getByText("No alerts")).toBeInTheDocument();
  });

  it("renders alerts from the store, newest first", () => {
    useBusStore.getState().ingestBusEvent("notify.send", {
      severity: "warning",
      title: "DD near limit",
      body: "ic_demo_5 at 4.2%",
      source: "alert-monitor",
    });
    useBusStore.getState().ingestBusEvent("notify.send", {
      severity: "critical",
      title: "Open-risk blocked",
      body: "would exceed 4% budget",
      source: "strategy-orchestrator",
    });
    render(<AlertFeed />);
    const items = screen.getAllByTestId("alert-item");
    expect(items.length).toBe(2);
    // newest first
    expect(items[0].textContent).toContain("Open-risk blocked");
    expect(items[0].textContent).toContain("critical");
    expect(items[1].textContent).toContain("DD near limit");
  });
});
