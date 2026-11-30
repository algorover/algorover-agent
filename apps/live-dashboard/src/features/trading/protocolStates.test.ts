import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import { describe, expect, it } from "vitest"
import { PROTOCOL_STATES } from "./protocolStates"

describe("trading protocol states", () => {
	it("are the contract's, word for word", () => {
		const contract = JSON.parse(readFileSync(resolve(process.cwd(), "../../contracts/trading/v1/trading-protocol.json"), "utf8")) as { states: Record<string, string[]> }
		expect(Object.fromEntries(Object.entries(PROTOCOL_STATES).map(([key, words]) => [key, [...words]]))).toEqual(contract.states)
	})
})
