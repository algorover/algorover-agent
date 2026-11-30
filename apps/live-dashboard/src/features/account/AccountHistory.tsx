import { Trash2 } from "lucide-react"
import { useCallback, useEffect, useState } from "react"
import i18n from "../../i18n"
import { tr } from "../../api/client"
import { callOperation } from "../../api/operations"
import { useConfirm } from "../../components/confirm/useConfirm"
import { AppearanceSetting } from "../../components/AccountMenu"
import { NetworkProxySetting } from "./NetworkProxySetting"
import { BacktestRetentionSetting } from "./BacktestRetentionSetting"
import { ReferralSection } from "./ReferralSection"
import { PlacementHint } from "./PlacementHint"
import { Button } from "../../components/ui/button"
import { Card } from "../../components/ui/card"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../../components/ui/table"
import type { AccountUser, Installation } from "../../model/types"

const utcDateTime = (value?: string) => {
  if (!value) return "—"
  const date = new Date(value)
  if (!Number.isFinite(date.getTime())) return "—"
  const format = new Intl.DateTimeFormat(i18n.language, { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23", timeZone: "UTC" })
  return `${format.format(date).replace(",", "")} UTC`
}

const strategyName = (row: Installation) => row.display_names?.[i18n.language] || row.display_names?.en || row.strategy_slug

export function AccountHistory({ user, onRedeem, placement }: {
  user: AccountUser | null
  /** Where the Host runs; absent when the Host does not say, and then the VPS note is not shown. */
  placement?: "local" | "remote"
  /** Open the redeem dialog with a reward code of the invite section filled in. */
  onRedeem?: (code: string) => void
}) {
  const confirm = useConfirm()
  const [rows, setRows] = useState<Installation[]>([])
  const [status, setStatus] = useState(() => tr("account.loading"))
  const load = useCallback(async () => {
    try {
      const history = await callOperation<{ installations: Installation[] }>("marketplace.history.list")
      setRows(history.installations)
      setStatus("")
    }
    catch { setStatus(tr("account.loadFailed")) }
  }, [])
  useEffect(() => { void load() }, [load, user?.id])
  const clear = async (slug: string, name: string) => {
    if (!await confirm({ title: tr("common.deleteAction"), description: tr("account.clearConfirm", { strategy: name }), confirmLabel: tr("common.deleteAction"), destructive: true })) return
    try {
      await callOperation("marketplace.history.delete", { strategy_slug: slug })
      await load()
    } catch {
      setStatus(tr("account.clearFailed"))
    }
  }
  return <section><div><p className="eyebrow">{tr("account.eyebrow")}</p><h2 className="m-0 text-[30px] leading-9 font-bold tracking-[-0.8px]">{user?.display_name ?? tr("account.title")}</h2><p className="mt-2 text-xs text-muted-foreground">{user?.email}</p>{placement !== undefined && <PlacementHint placement={placement} />}<h3 className="mt-7 mb-3 text-base leading-6 font-semibold">{tr("theme.appearance")}</h3><AppearanceSetting /><ReferralSection key={user?.id ?? ""} onRedeem={onRedeem} /><NetworkProxySection /><BacktestRetentionSection /><h3 className="mt-7 mb-1 text-base leading-6 font-semibold">{tr("account.history")}</h3><p className="mb-4 text-xs text-muted-foreground">{tr("account.historyHint")}</p></div>
    <Card className="gap-0 overflow-hidden border-border shadow-none"><Table><TableHeader><TableRow className="border-border hover:bg-transparent"><TableHead className="px-4">{tr("account.strategy")}</TableHead><TableHead>{tr("account.version")}</TableHead><TableHead>{tr("account.lastInstalled")}</TableHead><TableHead className="w-14" /></TableRow></TableHeader><TableBody>{rows.map((row) => <TableRow className="border-border hover:bg-hover" key={row.strategy_slug}><TableCell className="px-4 font-medium text-foreground">{strategyName(row)}{strategyName(row) !== row.strategy_slug && <span className="ml-2 text-xs font-normal text-muted-foreground">{row.strategy_slug}</span>}</TableCell><TableCell className="text-text-secondary">{row.last_installed_version}</TableCell><TableCell className="text-muted-foreground">{utcDateTime(row.last_client_installed_at)}</TableCell><TableCell><Button className="text-text-disabled hover:bg-hover hover:text-foreground" variant="ghost" size="icon" aria-label={tr("account.clearLabel", { strategy: strategyName(row) })} onClick={() => void clear(row.strategy_slug, strategyName(row))}><Trash2 size={14} /></Button></TableCell></TableRow>)}{!status && !rows.length && <TableRow className="border-border hover:bg-transparent"><TableCell colSpan={4} className="px-1.5 py-1.5 text-center text-xs text-muted-foreground">{tr("account.empty")}</TableCell></TableRow>}</TableBody></Table>{status && <p className="p-4 text-xs text-muted-foreground">{status}</p>}</Card>
  </section>
}

function NetworkProxySection() {
  return <><h3 className="mt-7 mb-3 text-base leading-6 font-semibold">{tr("networkProxy.title")}</h3><NetworkProxySetting /></>
}

function BacktestRetentionSection() {
  return <><h3 className="mt-7 mb-3 text-base leading-6 font-semibold">{tr("backtestRetention.title")}</h3><BacktestRetentionSetting /></>
}
