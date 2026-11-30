import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { EquityCurveChart } from "../src/components/EquityCurveChart";

describe("EquityCurveChart", () => {
  afterEach(cleanup);

  it("renders empty state when no points", () => {
    render(<EquityCurveChart points={[]} />);
    expect(screen.getByTestId("equity-chart-empty")).toBeInTheDocument();
  });

  it("renders chart container when points exist", () => {
    render(
      <EquityCurveChart
        points={[
          { ts_utc: "2026-06-04T09:00:00Z", equity: 100000, balance: 100000 },
          { ts_utc: "2026-06-04T09:05:00Z", equity: 99500, balance: 100000 },
        ]}
        floor={100000}
      />
    );
    expect(screen.getByTestId("equity-chart")).toBeInTheDocument();
  });
});
