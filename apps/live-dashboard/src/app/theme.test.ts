// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest"
import { applySavedTheme, currentTheme, setTheme } from "./theme"

afterEach(() => {
	window.localStorage.clear()
	delete document.documentElement.dataset.theme
})

describe("color theme", () => {
	it("restores the saved choice at startup without public/theme.js", () => {
		setTheme("light")
		delete document.documentElement.dataset.theme
		applySavedTheme()
		expect(currentTheme()).toBe("light")
		expect(document.documentElement.dataset.theme).toBe("light")
	})

	it("starts dark without a saved or with an unknown choice", () => {
		applySavedTheme()
		expect(document.documentElement.dataset.theme).toBe("dark")
		window.localStorage.setItem("algorover.theme", "sepia")
		applySavedTheme()
		expect(document.documentElement.dataset.theme).toBe("dark")
	})
})
