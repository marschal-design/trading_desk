// Toast store — the feedback channel for operator actions.
//
// A button that "did something" without saying what is the core UI complaint
// this addresses: every command resolves to exactly one toast (success or the
// real error code/message from the bus reply).

import { create } from "zustand";

export type ToastTone = "success" | "error" | "info";

export interface Toast {
  id: number;
  tone: ToastTone;
  title: string;
  detail?: string;
  ts: number;
}

const MAX_TOASTS = 5;
const AUTO_DISMISS_MS = 6000;

let nextId = 1;

export interface ToastStoreState {
  toasts: Toast[];
  push: (toast: Omit<Toast, "id" | "ts">) => number;
  dismiss: (id: number) => void;
  clear: () => void;
}

export const useToastStore = create<ToastStoreState>((set) => ({
  toasts: [],
  push: (toast) => {
    const id = nextId++;
    set((state) => ({
      toasts: [{ ...toast, id, ts: Date.now() }, ...state.toasts].slice(0, MAX_TOASTS),
    }));
    if (typeof window !== "undefined" && "setTimeout" in window) {
      window.setTimeout(() => {
        useToastStore.getState().dismiss(id);
      }, AUTO_DISMISS_MS);
    }
    return id;
  },
  dismiss: (id) =>
    set((state) => ({ toasts: state.toasts.filter((t) => t.id !== id) })),
  clear: () => set({ toasts: [] }),
}));

/** Push a toast from anywhere (no hook needed). */
export function toast(
  tone: ToastTone,
  title: string,
  detail?: string
): number {
  return useToastStore.getState().push({ tone, title, detail });
}
