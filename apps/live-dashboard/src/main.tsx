import { StrictMode } from "react"
import { createRoot } from "react-dom/client"
import "./index.css"
import App from "./App.tsx"
import { initializeI18n, resolveLocale } from "./i18n"
import { LocaleProvider } from "./i18n/LocaleProvider"
import { callOperation } from "./api/operations"
import { HostUnavailableError, startSession } from "./api/session"
import { behaviorTag } from "./api/behaviorTag"
import { HostUnavailable } from "./app/HostUnavailable"
import { applySavedTheme } from "./app/theme"
import type { DashboardIdentity } from "./model/types"

async function bootstrap() {
	applySavedTheme()
	let session = true
	try {
		await startSession()
	} catch (error) {
		if (!(error instanceof HostUnavailableError)) throw error
		session = false
	}
	let identity: DashboardIdentity = {}
	if (session) {
		try {
			identity = await callOperation<DashboardIdentity>("app.config.get")
		} catch {
			/* The shell still starts; the header shows an unknown environment. */
		}
	}
	const params = new URLSearchParams(window.location.search)
	let savedLanguage: string | null = null
	try {
		savedLanguage = localStorage.getItem("algorover.language")
	} catch {
		/* Storage can be disabled. */
	}
	const locale = resolveLocale({
		queryLanguage: params.get("lang"),
		queryLanguagePresent: params.has("lang"),
		serverLanguage: null,
		savedLanguage,
		browserLanguages: [...(navigator.languages ?? []), navigator.language],
	})
	await initializeI18n(locale)
	document.documentElement.lang = locale
	const root = createRoot(document.getElementById("root")!)
	if (!session) {
		root.render(<StrictMode><HostUnavailable /></StrictMode>)
		return
	}
	behaviorTag({ event: "algorover_opened" })
	behaviorTag({ event: "dashboard_opened" })
	behaviorTag({ event: "daily_active" })
	root.render(
		<StrictMode>
			<LocaleProvider initialLocale={locale}>
				<App identity={identity} />
			</LocaleProvider>
		</StrictMode>,
	)
}

void bootstrap().catch((error) => {
	console.error("AlgoRover dashboard initialization failed", error)
	document.getElementById("root")!.textContent = "AlgoRover could not initialize the dashboard."
})
