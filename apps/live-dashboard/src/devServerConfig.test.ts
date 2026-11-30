import { describe, expect, it, vi } from "vitest"
import {
  createViteConfig,
  localDashboardProxy,
  resolveLocalDashboardOrigin,
  setProxyRequestOrigin,
} from "../vite.config"

describe("Live Dashboard local Vite development", () => {
  it("uses a strict loopback development server and the running Local Dashboard by default", () => {
    const config = createViteConfig("local-dashboard")

    expect(config.server).toMatchObject({ host: "127.0.0.1", port: 5173, strictPort: true })
    expect(config.server?.proxy?.["/app/api"]).toMatchObject({
      target: "http://127.0.0.1:19797",
      changeOrigin: true,
    })
  })

  it("does not add the Local Dashboard proxy to ordinary Vite modes", () => {
    expect(createViteConfig("development").server).toBeUndefined()
    expect(createViteConfig("production").server).toBeUndefined()
  })

  it("accepts only an explicit loopback HTTP origin", () => {
    expect(resolveLocalDashboardOrigin("http://127.0.0.1:9797")).toBe("http://127.0.0.1:9797")

    for (const origin of [
      "https://127.0.0.1:19797",
      "http://localhost:19797",
      "http://127.0.0.1",
      "http://user:secret@127.0.0.1:19797",
      "http://127.0.0.1:19797/api",
      "https://api.algorover.ai",
      "not-a-url",
    ]) {
      expect(() => resolveLocalDashboardOrigin(origin)).toThrow(/ALGOROVER_LIVE_DASHBOARD_ORIGIN/)
    }
  })

  it("rewrites the proxied browser Origin while changeOrigin owns the Host header", () => {
    const setHeader = vi.fn()
    const target = "http://127.0.0.1:19797"

    setProxyRequestOrigin({ setHeader }, target)

    expect(localDashboardProxy(target).changeOrigin).toBe(true)
    expect(setHeader).toHaveBeenCalledWith("Origin", target)
  })
})
