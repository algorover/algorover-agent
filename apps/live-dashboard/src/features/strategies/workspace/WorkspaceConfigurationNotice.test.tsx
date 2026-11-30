// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, expect, it } from "vitest"
import { initializeI18n } from "../../../i18n"
import { WorkspaceConfigurationNotice } from "./WorkspaceConfigurationNotice"

afterEach(cleanup)

it("shows the version conflict in Chinese and allows explicit synchronization", async () => {
	await initializeI18n("zh-CN")
	let synchronizations = 0
	const onSync = () => { synchronizations += 1 }
	const conflicts = [{ field: "order_fraction", previous: 0.95, current: 0.4 }]
	const { rerender } = render(<WorkspaceConfigurationNotice conflicts={conflicts} disabled={false} onSync={onSync} />)
	expect(screen.getByRole("alert").textContent).toContain("0.95 → 0.4")
	expect(screen.getByRole("alert").textContent).toContain("回测和部署已暂停")
	fireEvent.click(screen.getByRole("button", { name: "同步当前版本配置" }))
	expect(synchronizations).toBe(1)
	rerender(<WorkspaceConfigurationNotice conflicts={conflicts} disabled={true} onSync={onSync} />)
	fireEvent.click(screen.getByRole("button", { name: "同步当前版本配置" }))
	expect(synchronizations).toBe(1)
})
