const normalize = (text: string) => text.toLowerCase().replace(/[-_\s]+/g, " ").trim()

export function matchesStrategyQuery(query: string, fields: Array<string | null | undefined>): boolean {
	const wanted = normalize(query)
	if (!wanted) return true
	return fields.some((field) => typeof field === "string" && normalize(field).includes(wanted))
}
