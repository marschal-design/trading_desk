import { afterEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ThemeToggle } from "../src/layout/ThemeToggle";
import { resolveTheme, useThemeStore } from "../src/store/themeStore";

describe("theme", () => {
  afterEach(() => {
    cleanup();
    useThemeStore.setState({ mode: "system", resolved: "dark" });
    delete document.documentElement.dataset.theme;
  });

  it("applies the chosen theme to the document and persists it", () => {
    render(<ThemeToggle />);
    fireEvent.click(screen.getByRole("button", { name: "Light" }));
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(window.localStorage.getItem("desk.theme")).toBe("light");
    expect(screen.getByRole("button", { name: "Light" })).toHaveAttribute("aria-pressed", "true");
  });

  it("follows the OS when set to auto", () => {
    useThemeStore.getState().setMode("dark");
    expect(resolveTheme("dark")).toBe("dark");
    useThemeStore.getState().setMode("system");
    expect(document.documentElement.dataset.theme).toBe(resolveTheme("system"));
    expect(useThemeStore.getState().mode).toBe("system");
  });
});

