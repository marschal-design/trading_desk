import { fileURLToPath } from "node:url";

import react from "@vitejs/plugin-react";
// `vitest/config` rather than `vite`: it types the `test` block below, which the
// plain Vite config would silently accept as an unknown key.
import { defineConfig } from "vitest/config";

const srcDir = fileURLToPath(new URL("./src", import.meta.url));

export default defineConfig({
  plugins: [react()],
  root: ".",
  base: "./",
  build: {
    outDir: "dist",
    emptyOutDir: true,
  },
  resolve: {
    alias: {
      "@": srcDir,
    },
  },
  server: {
    port: 5173,
    strictPort: true,
  },
  test: {
    globals: true,
    environment: "jsdom",
    // A real origin, so browser APIs that need one (localStorage for the theme
    // choice) behave the way they do in the Electron renderer instead of being
    // undefined under jsdom's default about:blank.
    environmentOptions: { jsdom: { url: "http://localhost/" } },
    setupFiles: ["./tests/setup.ts"],
    include: ["tests/**/*.test.ts", "tests/**/*.test.tsx"],
    exclude: ["tests/e2e/**", "node_modules"],
  },
});
