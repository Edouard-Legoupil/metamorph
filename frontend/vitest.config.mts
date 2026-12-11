import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
import { resolve } from "path";

// `__dirname` is a CommonJS global; this config is an ES module (.mts), and
// Vite's native config loader warns about the mismatch. import.meta.dirname is
// the ESM equivalent.

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: { "@": resolve(import.meta.dirname, "src") },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
    coverage: {
      provider: "v8",
      reporter: ["text", "lcov"],
      include: ["src/utils/**", "src/pages/kb/diff.ts", "src/pages/kb/activeInstance.ts"],
    },
  },
});
