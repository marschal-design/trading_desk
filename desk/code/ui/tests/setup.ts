import "@testing-library/jest-dom/vitest";

// jsdom under Node 26 leaves localStorage undefined: Node ships its own
// experimental localStorage that stays disabled without --localstorage-file, and
// it shadows jsdom's. The renderer legitimately persists small preferences (the
// theme choice), so give tests a real in-memory implementation.
if (!globalThis.localStorage) {
  const store = new Map<string, string>();
  const memoryStorage: Storage = {
    get length() {
      return store.size;
    },
    clear: () => store.clear(),
    getItem: (key: string) => store.get(key) ?? null,
    key: (index: number) => Array.from(store.keys())[index] ?? null,
    removeItem: (key: string) => {
      store.delete(key);
    },
    setItem: (key: string, value: string) => {
      store.set(key, String(value));
    },
  };
  Object.defineProperty(globalThis, "localStorage", { value: memoryStorage, configurable: true });
}

// recharts' ResponsiveContainer needs ResizeObserver, absent in jsdom.
if (!("ResizeObserver" in globalThis)) {
  (globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver = class {
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
  };
}

// Provide a default window.desk mock for component tests.
// Individual tests can override via beforeEach.
const noop = (): void => {};

(globalThis as unknown as { window: Record<string, unknown> }).window.desk = {
  busPublish: async () => ({ ok: true }),
  busSubscribe: async () => ({ ok: true }),
  busUnsubscribe: async () => ({ ok: true }),
  busCall: async () => ({ ok: true, result: {} }),
  busRestart: async () => ({ ok: true, action: "reconnect", ready: true, waitedMs: 0 }),
  onBusEvent: () => noop,
  onBusStatus: () => noop,
  getBusStatus: async () => "connected",
};
