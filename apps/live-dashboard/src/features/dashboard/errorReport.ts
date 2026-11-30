import { type DashboardError, tr } from "../../api/client"

/** Where a report was copied from: the page's name and the Runtime it ran on. */
export type ErrorReportContext = { page: string; version: string }

export function localTime(at: string): string {
	const date = new Date(at)
	if (Number.isNaN(date.getTime())) return at
	const pad = (value: number) => String(value).padStart(2, "0")
	const offset = -date.getTimezoneOffset()
	const minutes = Math.abs(offset) % 60
	const zone = `UTC${offset < 0 ? "-" : "+"}${Math.floor(Math.abs(offset) / 60)}${minutes ? `:${pad(minutes)}` : ""}`
	return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} `
		+ `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())} (${zone})`
}

export function errorReport(error: DashboardError, context: ErrorReportContext): string {
	const fields: Array<[string, string | undefined]> = [
		["time", localTime(error.at)],
		["page", context.page],
		["operation", error.operation],
		["message", error.message],
		["code", error.code],
		["request", error.request_id],
		["diagnostic", error.diagnostic_id],
		["version", context.version],
	]
	return [
		tr("errors.report.title"),
		...fields.flatMap(([field, value]) => (value ? [tr(`errors.report.${field}`, { value })] : [])),
		tr(error.request_id || error.diagnostic_id ? "errors.report.askWithReference" : "errors.report.askWithoutReference"),
	].join("\n")
}
