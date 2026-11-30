import { useState } from "react"
import { tr } from "@/api/client"
import { copyText } from "@/lib/clipboard"
import { Button } from "../../components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "../../components/ui/dialog"
import type { MarketplaceStrategy } from "@/model/types"
import styles from "./AnalyzePromptDialog.module.scss"

export function AnalyzePromptDialog({ strategy, onClose }: { strategy: MarketplaceStrategy; onClose: () => void }) {
	const question = tr("marketplace.aiPrompt", { name: strategy.name, slug: strategy.slug })
	const [copyStatus, setCopyStatus] = useState("")

	const copyQuestion = async () => {
		const copied = await copyText(question)
		setCopyStatus(tr(copied ? "marketplace.aiCopied" : "marketplace.aiCopyFailed"))
	}

	return (
		<Dialog open onOpenChange={(open) => { if (!open) onClose() }}>
			<DialogContent className={styles.dialog}>
				<DialogHeader>
					<DialogTitle>{tr("marketplace.aiDialogTitle")}</DialogTitle>
					<DialogDescription>{tr("marketplace.aiDialogDescription")}</DialogDescription>
				</DialogHeader>
				<textarea
					className={styles.question}
					aria-label={tr("marketplace.aiQuestion")}
					value={question}
					readOnly
					rows={8}
				/>
				{copyStatus && <p className={styles.copyStatus} role="status">{copyStatus}</p>}
				<DialogFooter>
					<Button variant="outline" onClick={onClose}>{tr("common.cancel")}</Button>
					<Button onClick={() => void copyQuestion()} disabled={!question.trim()}>{tr("marketplace.aiCopyQuestion")}</Button>
				</DialogFooter>
			</DialogContent>
		</Dialog>
	)
}
