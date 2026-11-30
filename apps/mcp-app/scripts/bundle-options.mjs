import path from "node:path";
import { fileURLToPath } from "node:url";
import { viteSingleFile } from "vite-plugin-singlefile";

const appRoot = fileURLToPath(new URL("..", import.meta.url));

/**
 * The in-chat card pages; each builds to one self-contained `dist/<name>.html`. `view` is every
 * card the model shows with algorover_view_present, routed by kind (ADR 0022).
 */
export const CARD_VIEWS = ["onboarding", "confirmation", "search-results", "view", "activities"];

/**
 * Budget per card page. The plugin reads at most 768 KiB per resource; staying well below it
 * leaves room for the P2 cards. The build fails above it.
 */
export const MAX_PAGE_BYTES = 600 * 1024;

export function englishOnlyZod() {
  const prefix = "\0zod-english-only:";
  return {
    name: "zod-english-only",
    enforce: "pre",
    resolveId(source, importer) {
      if (!importer || !/[\\/]node_modules[\\/]zod[\\/]/.test(importer) || !/locales[\\/]index\.js$/.test(source)) return null;
      return prefix + path.resolve(path.dirname(importer), source).replace(/index\.js$/, "en.js");
    },
    load(id) {
      return id.startsWith(prefix) ? `export { default as en } from ${JSON.stringify(id.slice(prefix.length))};` : null;
    },
  };
}

/**
 * Cards are written against the React API, like Dashboard and `@algorover/ui-kit`, and run on
 * Preact's compatibility layer: about 175 KB smaller per card (ADR 0021).
 */
export const cardResolve = {
  alias: [
    { find: "@algorover/ui-kit", replacement: path.join(appRoot, "../ui-kit/src/index.ts") },
    { find: /^react-dom\/client$/, replacement: "preact/compat/client" },
    { find: /^react-dom$/, replacement: "preact/compat" },
    { find: /^react\/jsx-runtime$/, replacement: "preact/jsx-runtime" },
    { find: /^react\/jsx-dev-runtime$/, replacement: "preact/jsx-dev-runtime" },
    { find: /^react$/, replacement: "preact/compat" },
  ],
  dedupe: ["preact"],
};

/** JSX of every source, the cards' and the ui-kit's, compiles to the automatic runtime (`react/jsx-runtime` → Preact). */
export const cardJsx = { jsx: { runtime: "automatic", importSource: "react" } };

export function cardConfig(view, outDir) {
  return {
    configFile: false,
    root: path.join(appRoot, "src", "views", view),
    base: "./",
    logLevel: "warn",
    plugins: [englishOnlyZod(), viteSingleFile({ removeViteModuleLoader: true })],
    resolve: cardResolve,
    oxc: cardJsx,
    build: {
      outDir,
      emptyOutDir: true,
      target: "es2022",
      modulePreload: false,
      reportCompressedSize: false,
    },
  };
}
