import { useEffect, useId, useState } from "react";
import { FileText, TriangleAlert } from "lucide-react";
import { CaretIcon, CopyIcon } from "../../components/icons";
import { tr } from "../../api/client";
import { Button } from "../../components/ui/button";
import { ago, dateTime } from "../../model/format";
import { modeLabel, reconcileProblemCause, reconcileProblemCode, reconcileProblemHint, reconcileProblemText } from "./statusText";
import type { Market } from "./store";
import styles from "./ReconcileStatus.module.scss";

export function ReconcileStatus({ status, venue, mode, onOpenLogs }: {
  status: Market["reconcile"] | undefined;
  venue: string;
  mode: string;
  onOpenLogs: () => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const [copyResult, setCopyResult] = useState("");
  const detailsId = useId();
  const healthy = status?.healthy && !status.stale;
  const problem = status?.healthy ? undefined : status?.problem;
  useEffect(() => { if (healthy) setExpanded(false); }, [healthy]);
  useEffect(() => { setCopyResult(""); }, [problem?.diagnostic_ref, problem?.detail]);
  if (!status) return null;
  if (healthy) return <span role="status" className={styles.healthy}>
    <i aria-hidden="true" />{tr("trading.reconcile.status", { ago: ago(status.at), result: tr("trading.reconcile.healthy") })}
  </span>;

  const code = problem && reconcileProblemCode(problem);
  const network = code === "network_unreachable";
  const step = problem ? tr(`trading.reconcile.steps.${problem.step}`, { defaultValue: problem.step }) : "";
  const pending = status.pending === true;
  const title = pending ? tr("live.dydxAwaitingReconcile")
    : code === "read_timeout" ? `${venue} · ${tr("trading.switcher.reconciling")}`
    : network ? tr("trading.reconcile.connectionTitle", { venue })
    : problem ? `${venue} · ${reconcileProblemCause(problem)}`
      : tr(status.healthy ? "trading.reconcile.staleTitle" : "trading.reconcile.unconfirmedTitle", { venue });
  const description = pending ? tr("live.dydxAwaitingReconcileDetail")
    : code === "read_timeout" ? tr("trading.reconcile.timeoutSummary", { step })
    : problem ? tr("trading.reconcile.failureSummary", { step })
    : tr(status.healthy ? "trading.reconcile.staleDescription" : "trading.reconcile.unconfirmedDescription");
  const hint = network && !problem?.via_company_proxy ? tr("trading.reconcile.networkHint") : reconcileProblemHint(problem);
  const lastSuccess = !pending && status.last_success_at
    ? tr("trading.reconcile.lastSuccessAt", { time: dateTime(status.last_success_at) }) : "";
  const hasDetails = problem && (!pending || Boolean(problem.detail));
  const copy = async (text: string) => {
    if (!navigator.clipboard?.writeText) { setCopyResult(tr("trading.reconcile.copyFailed")); return; }
    await navigator.clipboard.writeText(text).then(
      () => setCopyResult(tr("trading.reconcile.copied")),
      () => setCopyResult(tr("trading.reconcile.copyFailed")),
    );
  };
  // A pending reconciliation may carry a recovery preview, but has no actual failed step or diagnostic code.
  const diagnosticText = [
    `${venue} · ${modeLabel(mode)}`, pending ? title : status.at, pending ? "" : reconcileProblemText(problem),
    lastSuccess, problem?.detail, reconcileProblemHint(problem),
  ].filter(Boolean).join("\n");

  return <section className={styles.notice} aria-label={tr("trading.reconcile.noticeLabel", { venue })}>
    <div className={styles.heading}>
      <TriangleAlert className={styles.icon} aria-hidden="true" />
      <div className={styles.content}>
        <div className={styles.titleRow}>
          <strong className={styles.title}>{title}</strong>
          {!pending && <span className={styles.time}>{tr("trading.reconcile.checkedAt", { ago: ago(status.at) })}</span>}
        </div>
        <p className={styles.description} role="status">{[description, lastSuccess, hint].filter(Boolean).join(" ")}</p>
        <div className={styles.actions}>
          {hasDetails && <Button variant="ghost" size="sm" className={styles.link}
            aria-expanded={expanded} aria-controls={detailsId} onClick={() => setExpanded((value) => !value)}>
            {tr(expanded ? "trading.reconcile.hideDetails" : "trading.reconcile.showDetails")}
            <CaretIcon size={12} className={expanded ? `${styles.caret} ${styles.expanded}` : styles.caret} aria-hidden="true" />
          </Button>}
          <Button variant="ghost" size="sm" className={styles.link} onClick={onOpenLogs}>
            <FileText aria-hidden="true" />{tr("trading.reconcile.openLogs")}
          </Button>
        </div>
      </div>
    </div>
    {hasDetails && expanded && <div className={styles.details} id={detailsId}>
      {!pending && <dl className={styles.fields}>
        <div><dt>{tr("trading.reconcile.failureStep")}</dt><dd>{step}</dd></div>
        <div><dt>{tr("trading.reconcile.failureCode")}</dt><dd><code>{problem.code}</code></dd></div>
        {problem.venue_code && <div><dt>{tr("trading.reconcile.venueCode")}</dt><dd><code>{problem.venue_code}</code></dd></div>}
        {problem.venue_message && <div><dt>{tr("trading.reconcile.venueMessage")}</dt><dd><code>{problem.venue_message}</code></dd></div>}
        {problem.diagnostic_ref && <div><dt>{tr("trading.reconcile.referenceLabel")}</dt><dd className={styles.reference}>
          <code>{problem.diagnostic_ref}</code><Button variant="ghost" size="sm" className={styles.link}
            aria-label={tr("trading.reconcile.copyReference")} onClick={() => void copy(problem.diagnostic_ref!)}><CopyIcon aria-hidden="true" /></Button>
        </dd></div>}
      </dl>}
      {problem.detail && <>{!pending && <p className={styles.label}>{tr("trading.reconcile.rawError")}</p>}
        <pre className={styles.error}>{problem.detail}</pre></>}
      {network && <p className={styles.config}>{reconcileProblemHint(problem)}</p>}
      <div className={styles.actions}>
        <Button variant="ghost" size="sm" className={styles.link} onClick={() => void copy(diagnosticText)}>
          <CopyIcon aria-hidden="true" />{tr("trading.reconcile.copyDetails")}
        </Button>
        <span className={styles.copyResult} role="status">{copyResult}</span>
      </div>
    </div>}
  </section>;
}
