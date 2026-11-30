import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, fireEvent, cleanup } from "@testing-library/react";
import { KillSwitch } from "../src/components/KillSwitch";

describe("KillSwitch", () => {
  const publishCalls: { topic: string; payload: unknown }[] = [];

  beforeEach(() => {
    publishCalls.length = 0;
    (globalThis as unknown as { window: { desk: unknown } }).window.desk = {
      busPublish: async (topic: string, payload: unknown) => {
        publishCalls.push({ topic, payload });
        return { ok: true };
      },
      busSubscribe: async () => ({ ok: true }),
      busCall: async (topic: string, payload: unknown) => {
        publishCalls.push({ topic, payload });
        return { ok: true, result: { mode: "kill_all" } };
      },
      onBusEvent: () => () => undefined,
    };
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders arm button initially", () => {
    render(<KillSwitch />);
    expect(screen.getByTestId("kill-switch-arm")).toBeInTheDocument();
  });

  it("requires typing KILL before allowing confirm", () => {
    render(<KillSwitch />);
    fireEvent.click(screen.getByTestId("kill-switch-arm"));
    const dialog = screen.getByTestId("kill-switch-dialog");
    expect(dialog).toBeInTheDocument();
    const confirmBtn = screen.getByTestId("kill-switch-confirm");
    expect(confirmBtn).toBeDisabled();

    fireEvent.change(screen.getByTestId("kill-switch-input"), {
      target: { value: "kill" }, // lowercase — wrong
    });
    expect(confirmBtn).toBeDisabled();

    fireEvent.change(screen.getByTestId("kill-switch-input"), {
      target: { value: "KILL" },
    });
    expect(confirmBtn).not.toBeDisabled();
  });

  it("triggers crisis.kill_all on confirm", async () => {
    render(<KillSwitch />);
    fireEvent.click(screen.getByTestId("kill-switch-arm"));
    fireEvent.change(screen.getByTestId("kill-switch-input"), {
      target: { value: "KILL" },
    });
    fireEvent.click(screen.getByTestId("kill-switch-confirm"));

    // Allow async call to settle
    await new Promise((r) => setTimeout(r, 10));
    expect(publishCalls).toHaveLength(1);
    expect(publishCalls[0].topic).toBe("crisis.trigger");
    expect((publishCalls[0].payload as { mode?: string }).mode).toBe("kill_all");
    expect((publishCalls[0].payload as { confirmed?: boolean }).confirmed).toBe(true);
  });

  it("does NOT publish on cancel", async () => {
    render(<KillSwitch />);
    fireEvent.click(screen.getByTestId("kill-switch-arm"));
    fireEvent.click(screen.getByText("Cancel"));
    await new Promise((r) => setTimeout(r, 10));
    expect(publishCalls).toHaveLength(0);
    // Back to arm state
    expect(screen.getByTestId("kill-switch-arm")).toBeInTheDocument();
  });
});
