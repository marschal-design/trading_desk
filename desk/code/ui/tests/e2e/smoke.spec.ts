// Playwright smoke test — Phase 6b done criterium.
//
// Note: this runs against `npm run dev` (Vite dev server in browser),
// NOT inside Electron. The bus IPC bridge is therefore unavailable, so
// we stub window.desk via addInitScript before page load. Real Electron
// e2e would require electron's playwright integration — defer to MUSTDO.

import { test, expect } from "@playwright/test";

const STUB_SCRIPT = `
  (function () {
    const events = [];
    window.desk = {
      __killCalls: [],
      busPublish: async (topic, payload) => {
        if (topic === "crisis.kill_all") {
          window.desk.__killCalls.push({ topic, payload });
        }
        return { ok: true };
      },
      busSubscribe: async () => ({ ok: true }),
      busRequest: async () => ({ ok: true, result: {} }),
      onBusEvent: (handler) => {
        events.push(handler);
        return () => {
          const i = events.indexOf(handler);
          if (i >= 0) events.splice(i, 1);
        };
      },
      __pushEvent: (topic, payload) => {
        for (const h of events) h({ topic, payload });
      },
    };
  })();
`;

test.beforeEach(async ({ page }) => {
  await page.addInitScript(STUB_SCRIPT);
});

test("home tab renders module grid + log feed updates from injected events", async ({
  page,
}) => {
  await page.goto("/home");
  // Module grid present
  await expect(page.getByText("Modules")).toBeVisible();
  await expect(page.getByText("logging-module")).toBeVisible();

  // Inject a log event + verify it appears in the feed
  await page.evaluate(() => {
    (window as unknown as { desk: { __pushEvent: (t: string, p: unknown) => void } })
      .desk.__pushEvent("logs.event", { msg: "synthetic test event", level: "INFO" });
  });
  await expect(page.getByTestId("log-feed")).toContainText("logs.event");
});

test("management kill switch requires typing KILL then publishes crisis.kill_all", async ({
  page,
}) => {
  await page.goto("/management");
  await page.getByTestId("kill-switch-arm").click();

  // Dialog visible
  await expect(page.getByTestId("kill-switch-dialog")).toBeVisible();
  // Confirm disabled
  await expect(page.getByTestId("kill-switch-confirm")).toBeDisabled();

  // Wrong text — still disabled
  await page.getByTestId("kill-switch-input").fill("kill");
  await expect(page.getByTestId("kill-switch-confirm")).toBeDisabled();

  // Correct token enables + publishes
  await page.getByTestId("kill-switch-input").fill("KILL");
  await expect(page.getByTestId("kill-switch-confirm")).toBeEnabled();
  await page.getByTestId("kill-switch-confirm").click();

  // Wait briefly for async publish
  await page.waitForTimeout(100);

  const killCalls = await page.evaluate(
    () => (window as unknown as { desk: { __killCalls: unknown[] } }).desk.__killCalls
  );
  expect(killCalls.length).toBe(1);
});

test("crisis banner appears when a crisis event is pushed", async ({ page }) => {
  await page.goto("/home");
  await page.evaluate(() => {
    (window as unknown as { desk: { __pushEvent: (t: string, p: unknown) => void } })
      .desk.__pushEvent("crisis.kill_all", { mode: "kill_all" });
  });
  await expect(page.getByTestId("crisis-banner")).toBeVisible();
});
