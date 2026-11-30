import { defineConfig } from "vitest/config";
import { cardJsx, cardResolve, englishOnlyZod } from "./scripts/bundle-options.mjs";

// Card tests and the shared ui-kit tests run here on Preact; Dashboard runs the ui-kit tests on React.
export default defineConfig({
  plugins: [englishOnlyZod()],
  resolve: cardResolve,
  oxc: cardJsx,
  // The shared ui-kit and the Dashboards' hand-off parsers live beside this app.
  server: { fs: { allow: [".."] } },
  test: {
    dir: "..",
    include: ["mcp-app/tests/**/*.test.{ts,tsx}", "ui-kit/src/**/*.test.{ts,tsx}"],
    // DOM tests declare `@vitest-environment jsdom` themselves.
    environment: "node",
    // Bundled like the cards are, so zod runs with the same English-only locales.
    server: { deps: { inline: ["zod"] } },
  },
});
