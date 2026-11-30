// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, expect, it } from "vitest"
import { initializeI18n } from "../../i18n"
import { AccountSwitcher } from "./AccountSwitcher"
import type { AccountTile } from "./accountStatus"
import type { Account } from "./store"

beforeEach(async () => { await initializeI18n("en") })
afterEach(cleanup)

it("shows the owner's settlement currency rather than another wallet", () => {
    // When one account holds both USDT and USDC, the card must follow the currency the Runtime names.
    const account = { instances: {}, market: { account: { preferred_currency: "USDC", rows: [
        { currency: "USDT", total: "100000" }, { currency: "USDC", total: "100532.58" },
    ] } } } as Account
    const tile: AccountTile = { key: "deribit", venue: "DERIBIT", mode: "demo", status: "idle", account }
    render(<AccountSwitcher tiles={[tile]} selected={tile} onSelect={() => {}} />)
    expect(screen.getByRole("tab").textContent).toContain("100,532.58 USDC")
})

it("does not substitute another wallet when the settlement wallet is unknown", () => {
    const account = { instances: {}, market: { account: { preferred_currency: "USDC", rows: [
        { currency: "USDT", total: "100000" },
    ] } } } as Account
    const tile: AccountTile = { key: "deribit", venue: "DERIBIT", mode: "demo", status: "idle", account }
    render(<AccountSwitcher tiles={[tile]} selected={tile} onSelect={() => {}} />)
    expect(screen.getByRole("tab").textContent).not.toContain("100,000 USDT")
})

it("shows equity, which moves with open positions, and the unrealized P&L under it", () => {
    // OKX: cashBal 930.92 only changes when a position closes; eq follows the mark price.
    const account = { instances: {}, market: { account: { rows: [
        { currency: "USDT", total: "930.92", equity: "928.42", unrealized_pnl: "-2.5" },
    ] } } } as Account
    const tile: AccountTile = { key: "okx", venue: "OKX", mode: "live", status: "idle", account }
    render(<AccountSwitcher tiles={[tile]} selected={tile} onSelect={() => {}} />)
    const text = screen.getByRole("tab").textContent
    expect(text).toContain("928.42 USDT")
    expect(text).not.toContain("930.92")
    expect(text).toContain("Unrealized P&L -2.5")
    expect(screen.getByText("928.42 USDT").title).toContain("equity")
})

it("shows the balance where the exchange reports no equity, and no P&L line without a position", () => {
    for (const row of [{ currency: "USDT", total: "500", equity: null, unrealized_pnl: null },
        { currency: "USDT", total: "500" }, { currency: "USDT", total: "480", equity: "500", unrealized_pnl: "0" }]) {
        const account = { instances: {}, market: { account: { rows: [row] } } } as Account
        const tile: AccountTile = { key: "alpaca", venue: "ALPACA", mode: "live", status: "idle", account }
        render(<AccountSwitcher tiles={[tile]} selected={tile} onSelect={() => {}} />)
        const text = screen.getByRole("tab").textContent
        expect(text).toContain("500 USDT")
        expect(text).not.toContain("Unrealized")
        cleanup()
    }
})

it("shows a Korean exchange's KRW cash rather than the first dust coin it lists", () => {
    // Bithumb lists currencies in its own order and the first row is dust EL; without USDT the card should show KRW cash.
    const account = { instances: {}, market: { account: { rows: [
        { currency: "EL", total: "0.0000134" }, { currency: "ROM", total: "48993.4306" }, { currency: "KRW", total: "14969.435773" },
    ] } } } as Account
    const tile: AccountTile = { key: "bithumb", venue: "BITHUMB", mode: "live", status: "idle", account }
    render(<AccountSwitcher tiles={[tile]} selected={tile} onSelect={() => {}} />)
    const text = screen.getByRole("tab").textContent
    expect(text).toContain("KRW")
    expect(text).not.toContain("EL")
})
