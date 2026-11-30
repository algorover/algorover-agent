import { useCallback, useEffect, useRef, useState } from "react";
import {
  fill,
  formatFraction,
  preparedIntentFacts,
  preparedIntentOf,
  startEvidenceOf,
  stopReviewFacts,
  stopReviewOf,
  type PreparedIntent,
  type UiLocale,
} from "@algorover/ui-kit";
import { callCardTool, hostLocale, updateModelContext } from "../../bridge/host.js";
import type { CardProps } from "../../bridge/shell.js";
import {
  confirmationCopies,
  displayFor,
  modelSummary,
  parseConfirmationMeta,
  parseResultState,
  presentedResultRef,
  remainingText,
  SUBMITTED_POLL_MS,
  type ConfirmationMeta,
  type Display,
  type ResultState,
} from "../../model/confirmation.js";

// The card shows what the Host says about one attended confirmation. It reads the Host's state on
// every mount (a reload, a reopened thread, a Host restart), so it never offers a confirmation
// that already ran or expired; only the Host decides whether submit can run (ADR 0020).

/** A state the card is in before or besides the Host's answer. */
type Phase = "loading" | "remote" | "runtime_not_ready" | "reload_required" | "not_approved" | "read_failed" | "expired" | "submitting" | null;

export function ConfirmationCard({ host, toolResult, connectFailed }: CardProps) {
  const [meta, setMeta] = useState<ConfirmationMeta | null>(null);
  const [resultRef, setResultRef] = useState<string | null>(null);
  const [current, setCurrent] = useState<ResultState | null>(null);
  const [phase, setPhase] = useState<Phase>("loading");
  const [now, setNow] = useState(() => Date.now());
  const submittedSince = useRef<number | null>(null);
  const submittedHere = useRef(false);
  const reported = useRef<string | null>(null);
  // A live start needs the user's own acknowledgement in this card before Confirm works.
  const [acknowledged, setAcknowledged] = useState(false);
  const copy = confirmationCopies[hostLocale(host)];

  const show = useCallback((state: ResultState) => {
    if (state.state === "submitted") submittedSince.current ??= Date.now();
    setCurrent(state);
    setPhase(null);
    setNow(Date.now());
  }, []);

  const read = useCallback(async () => {
    if (host === null || resultRef === null) return;
    const answer = await callCardTool(host, "algorover_result_state", {
      result_ref: resultRef, revision: current?.revision ?? meta?.revision ?? 0, action: "read", binding: null,
    });
    if (answer.ok) {
      const state = parseResultState(answer.value);
      if (state !== null) return show(state);
      return setPhase("read_failed");
    }
    setPhase(answer.failure === "unavailable" ? "expired"
      : answer.failure === "runtime_not_ready" ? "runtime_not_ready"
      : answer.failure === "reload_required" ? "reload_required"
      : answer.failure === "not_approved" ? "not_approved" : "read_failed");
  }, [host, resultRef, current, meta, show]);

  const confirm = useCallback(async () => {
    if (host === null || meta === null || current === null || current.state !== "available") return;
    submittedHere.current = true;
    setPhase("submitting");
    const answer = await callCardTool(host, "algorover_result_state", {
      result_ref: meta.result_ref, revision: current.revision, action: "submit", binding: { binding_id: meta.binding_id },
    });
    const state = answer.ok ? parseResultState(answer.value) : null;
    // Whatever happened -- done, refused, timed out while the owner still runs -- the Host's state
    // is the answer; a refused submit never re-enables the button by itself.
    if (state !== null) show(state);
    else await read();
  }, [host, meta, current, show, read]);

  // Which confirmation this card shows. Hidden metadata carries the binding; a host that drops
  // `_meta` still gives the result reference in structuredContent; a phone gets neither.
  useEffect(() => {
    if (toolResult === null) return;
    const nextMeta = parseConfirmationMeta(toolResult._meta?.["algorover/confirmation"]);
    const nextRef = nextMeta?.result_ref ?? presentedResultRef(toolResult.structuredContent);
    setMeta((existing) => nextMeta ?? (existing?.result_ref === nextRef ? existing : null));
    setResultRef(nextRef);
    if (nextRef === null) setPhase("remote");
  }, [toolResult]);

  useEffect(() => {
    if (host !== null && resultRef !== null && current === null) void read();
    // Read once per confirmation; later reads are explicit (poll, retry, after submit).
  }, [host, resultRef]);

  const display: Display = phase ?? (current === null ? "loading" : displayFor(current, now, submittedSince.current));

  // While running, read again; while confirmable, keep the countdown and the deadline honest.
  useEffect(() => {
    if (display === "submitted") {
      const timer = setTimeout(() => void read(), SUBMITTED_POLL_MS);
      return () => clearTimeout(timer);
    }
    if (display === "confirmable") {
      const timer = setTimeout(() => setNow(Date.now()), 1_000);
      return () => clearTimeout(timer);
    }
    return undefined;
  }, [display, now, read]);

  // Only the outcome of a confirmation made in this card is told; viewing an old card adds nothing.
  useEffect(() => {
    if (host === null || current === null || !submittedHere.current) return;
    const summary = modelSummary(current, copy);
    if (summary !== null && summary !== reported.current) {
      reported.current = summary;
      void updateModelContext(host, summary);
    }
  }, [host, current, copy]);

  const snapshot = current?.snapshot ?? meta?.snapshot;
  const locale = hostLocale(host);
  const prepared = preparedIntentOf(meta?.details);
  const facts = prepared ? preparedIntentFacts(prepared, { locale, evidence: startEvidenceOf(meta?.details) }) : null;
  const review = stopReviewOf(meta?.details);
  const reviewed = review ? stopReviewFacts(review, { locale }) : null;
  const needsAck = facts?.live === true;
  const title = current?.snapshot?.title ?? meta?.snapshot?.title ?? "";
  const resolvedPhase = connectFailed ? "read_failed" : display;

  return (
    <section className="panel">
      <h1>{snapshot?.title ?? copy.reviewRequired}</h1>
      {facts ? (
        <>
          {/* Where this start is: prepared by the engine, confirmed here, then running. */}
          <ol className="steps">
            {copy.steps.map((step, index) => (
              <li key={step} className={stepClass(index, resolvedPhase)}>{step}</li>
            ))}
          </ol>
          <p className="badges">{riskBadges(prepared, copy, locale).map((badge) => <span key={badge.text} className={badge.danger ? "badge danger" : "badge"}>{badge.text}</span>)}</p>
          {facts.live && <p className="live-warning">{copy.live}</p>}
          {/* Exactly what will run, as the engine froze it; not the request's own description. */}
          <dl className="facts">
            {facts.facts.map((fact) => [<dt key={`${fact.key}-label`}>{fact.label}</dt>, <dd key={`${fact.key}-value`}>{fact.value}</dd>])}
          </dl>
          {facts.warnings.map((warning) => <p key={warning} className="notice">{warning}</p>)}
          <p className="safety">{facts.safety}</p>
        </>
      ) : reviewed ? (
        <>
          {/* A stop, halt or flatten: what it does and exactly what it will touch, read just now. */}
          <p className={reviewed.closes ? "live-warning" : "summary"}>{reviewed.effect}</p>
          <dl className="facts">
            <dt>{reviewed.labels.positions}</dt><dd>{reviewed.positions.length ? reviewed.positions.join("；") : reviewed.labels.none}</dd>
            <dt>{reviewed.labels.orders}</dt><dd>{reviewed.orders.length ? reviewed.orders.join("；") : reviewed.labels.none}</dd>
          </dl>
          {reviewed.warnings.map((warning) => <p key={warning} className="notice">{warning}</p>)}
        </>
      ) : snapshot?.summary ? <p className="summary">{snapshot.summary}</p> : null}
      <Status display={resolvedPhase} title={title} current={current} copy={copy} />
      {resolvedPhase === "confirmable" && current !== null && (
        meta === null || meta.result_ref !== current.result_ref
          ? <p className="status">{copy.missingBinding}</p>
          : (
            <>
              {remainingText(current, now) && <p className="deadline">{fill(copy.remaining, { time: remainingText(current, now) })}</p>}
              {needsAck && (
                <label className="ack">
                  <input type="checkbox" checked={acknowledged} onChange={(event) => setAcknowledged(event.currentTarget.checked)} />
                  <span>{copy.liveAck}</span>
                </label>
              )}
              <button type="button" className={reviewed?.closes || needsAck ? "primary danger" : "primary"}
                disabled={needsAck && !acknowledged} onClick={() => void confirm()}>{copy.confirm}</button>
            </>
          )
      )}
      {resolvedPhase === "submitting" && <button type="button" className="primary" disabled>{copy.submitting}</button>}
      {(resolvedPhase === "runtime_not_ready" || resolvedPhase === "read_failed" || resolvedPhase === "not_approved") && !connectFailed && (
        <button type="button" className="secondary" onClick={() => void read()}>{copy.retry}</button>
      )}
    </section>
  );
}

function stepClass(index: number, display: Display): string | undefined {
  if (index === 0 || display === "resolved") return "done";
  return index === 1 && (display === "confirmable" || display === "submitting") ? "current" : undefined;
}

function riskBadges(prepared: PreparedIntent | null, copy: (typeof confirmationCopies)["en"], locale: UiLocale): Array<{ text: string; danger: boolean }> {
  if (prepared === null) return [];
  const badges: Array<{ text: string; danger: boolean }> = [];
  const leverages = (prepared.plan?.instruments ?? []).map((item) => item?.leverage).filter((value): value is number => typeof value === "number");
  if (leverages.length) {
    const highest = Math.max(...leverages);
    badges.push({ text: fill(copy.leverageBadge, { value: highest }), danger: highest > 3 });
  }
  const exposure = prepared.plan?.max_total_exposure_fraction;
  if (typeof exposure === "number") badges.push({ text: fill(copy.exposureBadge, { value: formatFraction(exposure, locale) }), danger: exposure > 1 });
  return badges;
}

function Status({ display, title, current, copy }: {
  display: Display;
  title: string;
  current: ResultState | null;
  copy: (typeof confirmationCopies)["en"];
}) {
  if (display === "loading") return <p className="status">{copy.loading}</p>;
  if (display === "confirmable" || display === "submitting") return null;
  const code = current?.outcome?.failure_code;
  const refs = current?.snapshot?.resource_refs ?? [];
  return (
    <div className={`status state-${display}`} role={display === "failed" || display === "unknown" ? "alert" : "status"}>
      <p>{fill(copy.status[display], { title })}</p>
      {code && (display === "failed" || display === "unknown") && <p className="detail">{fill(copy.failureCode, { code })}</p>}
      {display === "resolved" && refs.length > 0 && <p className="detail">{fill(copy.references, { refs: refs.join(", ") })}</p>}
    </div>
  );
}
