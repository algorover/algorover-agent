import { defineConfig, type ProxyOptions, type UserConfig } from "vite"
import react from "@vitejs/plugin-react"
import tailwindcss from "@tailwindcss/vite"
import { fileURLToPath, URL } from "node:url"

const LOCAL_DASHBOARD_MODE = "local-dashboard"
const DEFAULT_LOCAL_DASHBOARD_ORIGIN = "http://127.0.0.1:19797"

export function resolveLocalDashboardOrigin(
  value = process.env.ALGOROVER_LIVE_DASHBOARD_ORIGIN ?? DEFAULT_LOCAL_DASHBOARD_ORIGIN,
): string {
  let parsed: URL
  try {
    parsed = new URL(value)
  } catch {
    throw new Error("ALGOROVER_LIVE_DASHBOARD_ORIGIN must be a valid URL")
  }
  if (
    parsed.protocol !== "http:" ||
    parsed.hostname !== "127.0.0.1" ||
    !parsed.port ||
    parsed.username ||
    parsed.password ||
    parsed.pathname !== "/" ||
    parsed.search ||
    parsed.hash
  ) {
    throw new Error(
      "ALGOROVER_LIVE_DASHBOARD_ORIGIN must be an explicit http://127.0.0.1:<port> origin",
    )
  }
  return parsed.origin
}

export function setProxyRequestOrigin(
  request: { setHeader(name: string, value: string): void },
  target: string,
): void {
  request.setHeader("Origin", target)
}

export function localDashboardProxy(target: string): ProxyOptions {
  return {
    target,
    changeOrigin: true,
    configure(proxy) {
      proxy.on("proxyReq", (request) => setProxyRequestOrigin(request, target))
    },
  }
}

export function createViteConfig(mode: string): UserConfig {
  const localDashboard = mode === LOCAL_DASHBOARD_MODE
  return {
    plugins: [react(), tailwindcss()],
    resolve: {
      alias: {
        "@": fileURLToPath(new URL("./src", import.meta.url)),
        // Shared presentation with the in-chat cards (ADR 0021); React is this app's own.
        "@algorover/ui-kit": fileURLToPath(new URL("../ui-kit/src/index.ts", import.meta.url)),
      },
      dedupe: ["react", "react-dom"],
    },
    base: "/assets/app/",
    build: {
      outDir: "../../python/algorover-live/src/algorover/ui_assets/app",
      emptyOutDir: true,
    },
    ...(localDashboard
      ? {
          server: {
            host: "127.0.0.1",
            port: 5173,
            strictPort: true,
            fs: { allow: [".", "../ui-kit"] },
            proxy: {
              "/app/api": localDashboardProxy(resolveLocalDashboardOrigin()),
            },
          },
        }
      : {}),
  }
}

export default defineConfig(({ mode }) => createViteConfig(mode))
