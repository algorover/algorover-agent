import { defineConfig } from "vitest/config"
import { fileURLToPath, URL } from "node:url"

export default defineConfig({
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
      "@algorover/ui-kit": fileURLToPath(new URL("../ui-kit/src/index.ts", import.meta.url)),
    },
    dedupe: ["react", "react-dom"],
  },
  server: {
    host: "127.0.0.1",
    // The shared ui-kit lives beside this app; its tests run here on React too.
    fs: { allow: [".", "../ui-kit"] },
  },
  test: {
    dir: "..",
    // Positions the Dashboard remembers must not carry over from one test to the next.
    setupFiles: ["./src/test/setup.ts"],
    include: ["live-dashboard/src/**/*.test.{ts,tsx}", "ui-kit/src/**/*.test.{ts,tsx}"],
  },
})
