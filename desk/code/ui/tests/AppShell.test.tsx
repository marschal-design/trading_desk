import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { AppShell } from "../src/layout/AppShell";
import { NAV_GROUPS } from "../src/layout/SideNav";
import { useBusStore } from "../src/store/busStore";

function renderShell(initialPath = "/home"): void {
  render(
    <MemoryRouter initialEntries={[initialPath]}>
      <Routes>
        <Route element={<AppShell />}>
          <Route path="/home" element={<p>overview body</p>} />
          <Route path="/strategy-manager" element={<p>strategies body</p>} />
        </Route>
      </Routes>
    </MemoryRouter>
  );
}

describe("AppShell", () => {
  beforeEach(() => useBusStore.setState({ busStatus: "connected", reconnectEpoch: 0 }));
  afterEach(cleanup);

  it("renders every nav group and link", () => {
    renderShell();
    expect(screen.getByRole("navigation", { name: "Primary" })).toBeInTheDocument();
    for (const group of NAV_GROUPS) {
      expect(screen.getByText(group.label)).toBeInTheDocument();
      for (const item of group.items) {
        expect(screen.getByRole("link", { name: item.label })).toBeInTheDocument();
      }
    }
  });

  it("marks the current route as active and renders the page inside the shell", () => {
    renderShell("/strategy-manager");
    expect(screen.getByRole("link", { name: "Strategies" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByText("strategies body")).toBeInTheDocument();
    expect(screen.getByText("Brain online")).toBeInTheDocument();
  });

  it("shows no degraded strip while connected", () => {
    renderShell();
    expect(screen.queryByTestId("conn-banner")).toBeNull();
  });

  it("says that closing the window does not stop the brain", () => {
    renderShell();
    expect(screen.getByTestId("bus-badge").getAttribute("title")).toMatch(/keeps running/i);
  });

  it("shows a degraded strip when the bus is down", () => {
    useBusStore.setState({ busStatus: "disconnected" });
    renderShell();
    expect(screen.getByTestId("conn-banner").getAttribute("data-status")).toBe("disconnected");
    expect(screen.getByText("Offline")).toBeInTheDocument();
  });

  it("surfaces a crisis with a resume action instead of a generic banner", () => {
    useBusStore.setState({ crisisActive: true });
    renderShell();
    expect(screen.getByRole("alert")).toHaveTextContent(/Crisis lock active/i);
    expect(screen.getByRole("button", { name: /resume trading/i })).toBeInTheDocument();
    expect(screen.queryByTestId("conn-banner")).toBeNull();
  });

  it("requires typing RESUME before the lock can be cleared", () => {
    useBusStore.setState({ crisisActive: true });
    renderShell();
    fireEvent.click(screen.getByRole("button", { name: /resume trading/i }));
    const confirm = screen.getByTestId("resume-confirm");
    expect(confirm).toBeDisabled();
    fireEvent.change(screen.getByTestId("resume-confirm-input"), {
      target: { value: "RESUME" },
    });
    expect(confirm).not.toBeDisabled();
  });
});
