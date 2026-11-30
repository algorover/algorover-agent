import { hostLocale } from "../../bridge/host.js";
import type { CardProps } from "../../bridge/shell.js";
import { useHostView } from "../../bridge/useHostView.js";
import { Notice } from "../../components/Notice.js";
import { BacktestCard } from "./cards/BacktestCard.js";
import { ConfigurationCard } from "./cards/ConfigurationCard.js";
import { IncidentCard } from "./cards/IncidentCard.js";
import { GlossaryCard, InstalledCard, LeaderboardCard } from "./cards/LookupCards.js";
import { MonitorCard } from "./cards/MonitorCard.js";
import { TaskCard } from "./cards/TaskCard.js";
import { viewCopies } from "./copy.js";
import type { CardContext } from "./parts.js";

const CARDS = {
  backtest: BacktestCard,
  configuration: ConfigurationCard,
  monitor: MonitorCard,
  incident: IncidentCard,
  task: TaskCard,
  leaderboard: LeaderboardCard,
  installed: InstalledCard,
  glossary: GlossaryCard,
} as const;

export function ViewCard({ host, toolResult, connectFailed }: CardProps) {
  const locale = hostLocale(host);
  const copy = viewCopies[locale];
  const handle = useHostView(host, toolResult);
  const { view, notice } = handle;
  if (connectFailed) return <Notice tone="error" text={copy.common.readFailed} />;
  if (view === null) {
    const stuck = notice === "readFailed" || notice === "notApproved";
    const retry = notice === "runtimeNotReady" || stuck ? { label: copy.common.tryAgain, run: () => void handle.read() } : undefined;
    return <Notice tone={notice === "loading" ? "info" : "error"} text={copy.common[notice]}
      detail={stuck && handle.detail !== null ? handle.detail : undefined} action={retry} />;
  }
  const readOnly = view.access === "read_only";
  const context: CardContext = { host, locale, copy, view, handle, canAct: !readOnly && view.status !== "working" };
  const Card = CARDS[view.kind];
  return (
    <section className={`panel view-${view.kind}`} aria-busy={handle.busy || view.status === "working"}>
      {readOnly && (
        <div className="read-only">
          <p className="detail">{copy.common.readOnly}</p>
          {/* A task stays with its conversation; that conversation already has its own. */}
          {view.kind !== "task" && (
            <button type="button" className="secondary" disabled={handle.busy} onClick={() => void handle.act("fork")}>{copy.common.continueHere}</button>
          )}
        </div>
      )}
      <Card {...context} />
      {view.status === "working" && <p className="detail" role="status">{copy.common.working}</p>}
    </section>
  );
}
