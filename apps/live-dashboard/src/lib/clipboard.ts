export async function copyText(text: string): Promise<boolean> {
	try {
		if (navigator.clipboard?.writeText) {
			await navigator.clipboard.writeText(text)
			return true
		}
	} catch {
		/* Refused (permissions policy, no focus): try the selection copy below. */
	}
	const area = document.createElement("textarea")
	area.value = text
	area.setAttribute("readonly", "")
	area.style.position = "fixed"
	area.style.opacity = "0"
	document.body.appendChild(area)
	area.select()
	try {
		return document.execCommand("copy")
	} catch {
		return false
	} finally {
		area.remove()
	}
}
