import { tr } from "../../api/client"
import type { CustomMarketPreset } from "../../api/customStrategies"

export function MarketPresets({ presets, quote }: { presets: CustomMarketPreset[]; quote: string }) {
	const following = presets.filter((item) => item.action === "update").map((item) => item.preset)
	const staying = presets.filter((item) => item.action !== "update").map((item) =>
		item.reason === "other_symbol" && item.symbols.length > 0
			? `${item.preset} (${item.symbols.map((symbol) => `${symbol}/${quote}`).join(", ")})` : item.preset)
	if (following.length === 0 && staying.length === 0) return null
	return (
		<div className="custom-market-presets">
			{following.length > 0 && <p>{tr("custom.market.presetsFollow", { presets: following.join(", ") })}</p>}
			{staying.length > 0 && <p className="custom-muted">{tr("custom.market.presetsStay", { presets: staying.join(", ") })}</p>}
		</div>
	)
}
