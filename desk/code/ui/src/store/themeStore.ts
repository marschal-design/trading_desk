// themeStore — dark/light, with "system" as the default.
//
// The resolved theme lands on <html data-theme="…"> so tokens.css can swap every
// variable at once; no component needs to know which theme is active. The choice
// is persisted, and "system" keeps following the OS while the app is open.

import { create } from "zustand";

export type ThemeMode = "system" | "dark" | "light";
export type ResolvedTheme = "dark" | "light";

const STORAGE_KEY = "desk.theme";
const MEDIA = "(prefers-color-scheme: light)";

function readStoredMode(): ThemeMode {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw === "dark" || raw === "light" || raw === "system") return raw;
  } catch {
    // localStorage unavailable (privacy mode) — fall through to the default.
  }
  return "system";
}

export function resolveTheme(mode: ThemeMode): ResolvedTheme {
  if (mode !== "system") return mode;
  if (typeof window === "undefined" || !window.matchMedia) return "dark";
  return window.matchMedia(MEDIA).matches ? "light" : "dark";
}

export function applyTheme(theme: ResolvedTheme): void {
  if (typeof document === "undefined") return;
  document.documentElement.dataset.theme = theme;
}

interface ThemeState {
  mode: ThemeMode;
  resolved: ResolvedTheme;
  setMode: (mode: ThemeMode) => void;
}

export const useThemeStore = create<ThemeState>((set) => ({
  mode: "system",
  resolved: "dark",
  setMode: (mode) => {
    try {
      localStorage.setItem(STORAGE_KEY, mode);
    } catch {
      // Persisting is best-effort; the switch still works for this session.
    }
    const resolved = resolveTheme(mode);
    applyTheme(resolved);
    set({ mode, resolved });
  },
}));

/** Apply the stored/system theme once and keep following the OS while on "system". */
export function initTheme(): () => void {
  const mode = readStoredMode();
  const resolved = resolveTheme(mode);
  applyTheme(resolved);
  useThemeStore.setState({ mode, resolved });

  if (!window.matchMedia) return () => undefined;
  const media = window.matchMedia(MEDIA);
  const onChange = (): void => {
    if (useThemeStore.getState().mode !== "system") return;
    const next = resolveTheme("system");
    applyTheme(next);
    useThemeStore.setState({ resolved: next });
  };
  media.addEventListener("change", onChange);
  return () => media.removeEventListener("change", onChange);
}
