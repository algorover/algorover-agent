import { tr } from "../api/client"
import { Button } from "../components/ui/button"

export function HostUnavailable() {
	return (
		<main className="grid min-h-screen place-items-center bg-[var(--background)] p-6">
			<section className="grid max-w-md gap-3 text-center" role="alert">
				<img className="mx-auto" src={`${import.meta.env.BASE_URL}brand/icon.png`} width="40" height="40" alt="" />
				<h1 className="text-lg font-semibold">{tr("session.unavailableTitle")}</h1>
				<p className="text-sm text-text-secondary">{tr("session.unavailable")}</p>
				<Button className="mx-auto" onClick={() => window.location.reload()}>{tr("session.reload")}</Button>
			</section>
		</main>
	)
}
