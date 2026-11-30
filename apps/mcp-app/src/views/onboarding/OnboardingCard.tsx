import { useCallback, useEffect, useRef, useState } from "react";
import { RecommendationCard, fill, orderRecommendationCards, recommendationErrorLabel } from "@algorover/ui-kit";
import { callCardTool, canSendMessage, hostLocale, sendUserMessage, updateModelContext } from "../../bridge/host.js";
import type { CardProps } from "../../bridge/shell.js";
import { DashboardAction } from "../../components/DashboardAction.js";
import { Notice } from "../../components/Notice.js";
import type { CardCall } from "../../model/card-call.js";
import { copies, isLocale, type Locale } from "../../model/onboarding.js";
import { actionId, parseOnboardingView, viewIdOf, type OnboardingView } from "../../model/view.js";

// The questionnaire and its recommendation live in the Host (ADR 0020). The card renders the
// view the Host returns and asks for named actions; after a reload or in a reopened thread it
// reads the same view back, so answers and the three recommended strategies are not lost.

type NoticeKind = "loading" | "runtimeNotReady" | "reloadRequired" | "unavailable" | "legacy" | "remote" | "readFailed" | "notApproved";

export const RECOMMENDING_POLL_MS = 2_000;

export function OnboardingCard({ host, toolInput, toolResult, connectFailed }: CardProps) {
  // Until the tool names it (a hidden result names nothing), the host's own language.
  const [named, setLocale] = useState<Locale | null>(null);
  const locale: Locale = named ?? hostLocale(host);
  const [viewId, setViewId] = useState<string | null>(null);
  const [view, setView] = useState<OnboardingView | null>(null);
  const [notice, setNotice] = useState<NoticeKind>("loading");
  const [busy, setBusy] = useState(false);
  // What the assistant said when a call failed without a named reason.
  const [detail, setDetail] = useState<string | null>(null);
  // The user asked, from this card, to answer in the chat instead.
  const [askedForText, setAskedForText] = useState(false);
  // What the conversation already carries: the view as first loaded, then each change pushed since.
  const reported = useRef<string | null>(null);

  const show = useCallback((next: OnboardingView) => {
    setView(next);
    setViewId(next.view_id);
    setLocale(next.locale);
    // Only a change made while this card is open is told (a reopened thread adds nothing); the Host
    // has text only for a recommendation, so restarting withdraws it.
    if (reported.current === null) {
      reported.current = next.model_summary;
    } else if (next.model_summary !== reported.current && host !== null) {
      reported.current = next.model_summary;
      void updateModelContext(host, next.model_summary);
    }
  }, [host]);

  const settle = useCallback((answer: CardCall) => {
    if (answer.ok) {
      const next = parseOnboardingView(answer.value);
      if (next !== null) return show(next);
      return setNotice("readFailed");
    }
    setView(null);
    setDetail(answer.detail ?? null);
    setNotice(answer.failure === "runtime_not_ready" ? "runtimeNotReady"
      : answer.failure === "reload_required" ? "reloadRequired"
      : answer.failure === "unavailable" ? "unavailable"
      : answer.failure === "not_approved" ? "notApproved" : "readFailed");
  }, [show]);

  const load = useCallback(async (id: string) => {
    if (host === null) return;
    settle(await callCardTool(host, "algorover_view_get", { view_id: id, kind: "onboarding" }));
  }, [host, settle]);

  const act = useCallback(async (action: string, payload: Record<string, unknown> = {}) => {
    if (host === null || view === null || busy) return;
    setBusy(true);
    const answer = await callCardTool(host, "algorover_view_act", {
      view_id: view.view_id, kind: "onboarding", expected_revision: view.revision,
      action_id: actionId(), action, payload,
    });
    setBusy(false);
    settle(answer);
  }, [host, view, busy, settle]);

  // The tool's arguments name the language before the result arrives.
  useEffect(() => {
    if (isLocale(toolInput?.locale) && view === null) setLocale(toolInput.locale);
  }, [toolInput, view]);

  // Which view this card shows, from the tool result.
  useEffect(() => {
    if (toolResult === null) return;
    const content = toolResult.structuredContent !== null && typeof toolResult.structuredContent === "object"
      ? toolResult.structuredContent as Record<string, unknown> : null;
    if (isLocale(content?.locale)) setLocale(content.locale);
    const id = viewIdOf(toolResult.structuredContent, toolResult._meta);
    if (id === null) {
      // No view: a result from before ADR 0020, the Runtime was not running when the questionnaire
      // was opened, or a host that redacts tool results (a phone viewing a desktop thread).
      setNotice(content?.schema === "algorover-strategy-onboarding-v1" ? "legacy"
        : typeof content?.message === "string" ? "runtimeNotReady" : "remote");
      return;
    }
    setViewId((current) => current ?? id);
  }, [toolResult]);

  // Read the view once the host is connected; the Host's answer is the only state.
  useEffect(() => {
    if (host !== null && viewId !== null && view === null) void load(viewId);
  }, [host, viewId, view, load]);

  // A recommendation is being computed: read again until it settles.
  useEffect(() => {
    if (view?.status !== "recommending" || viewId === null) return;
    const timer = setTimeout(() => void load(viewId), RECOMMENDING_POLL_MS);
    return () => clearTimeout(timer);
  }, [view, viewId, load]);

  const copy = copies[locale];
  const header = (
    <header className="header">
      <p className="eyebrow">AlgoRover Live</p>
      <h1>{copy.title}</h1>
      <p className="subtitle">{copy.subtitle}</p>
    </header>
  );

  if (connectFailed) return <>{header}<Notice tone="error" text={copy.view.readFailed} /></>;
  if (view === null) {
    // The card cannot reach AlgoRover here (the assistant refused the call, or the user did not allow it).
    const stuck = notice === "readFailed" || notice === "notApproved";
    const retry = (notice === "runtimeNotReady" || stuck) && viewId !== null
      ? { label: copy.view.tryAgain, run: () => void load(viewId) } : undefined;
    // The same seven questions as text: the message is the user's own request for it.
    const useText = stuck && host !== null && canSendMessage(host) && !askedForText
      ? { label: copy.view.useText, run: () => { setAskedForText(true); void sendUserMessage(host, copy.view.useTextMessage).catch(() => setAskedForText(false)); } }
      : undefined;
    return <>{header}<Notice tone={notice === "loading" ? "info" : "error"} text={copy.view[notice]}
      detail={stuck && detail !== null ? fill(copy.view.failureDetail, { detail }) : undefined} action={retry} more={useText} /></>;
  }

  const readOnly = view.access === "read_only";
  const readOnlyBar = readOnly && (
    <section className="read-only">
      <p className="hint">{copy.view.readOnly}</p>
      <button type="button" className="primary" disabled={busy} onClick={() => void act("fork")}>{copy.view.continueHere}</button>
    </section>
  );
  const control = (label: string, className: string, run: () => void) => (
    <button type="button" className={className} disabled={busy || readOnly} onClick={run}>{label}</button>
  );

  if (view.status === "recommended" && view.recommendation !== null) {
    return (
      <>
        <header className="header">
          <h1>{copy.resultsTitle}</h1>
          <p className="subtitle">{copy.resultHint}</p>
        </header>
        <section className="cards">
          {orderRecommendationCards(view.recommendation.cards).map((card) => (
            <RecommendationCard
              key={`${card.slug}@${card.version}`}
              card={card}
              locale={locale}
              density="compact"
              actions={(
                <DashboardAction
                  host={host}
                  locale={locale}
                  target={{ kind: "strategy", slug: card.slug, version: card.version, content_sha256: card.content_sha256 }}
                  onOpened={() => void act("dashboard_opened", { slug: card.slug, version: card.version })}
                />
              )}
            />
          ))}
        </section>
        {control(copy.retry, "back", () => void act("restart"))}
        {readOnlyBar}
      </>
    );
  }

  return (
    <>
      {header}
      {view.conflict && <p className="hint">{copy.view.changed}</p>}
      {view.status === "recommending" || busy && view.status === "review" ? (
        <section className="loading">{copy.loading}</section>
      ) : view.status === "failed" ? (
        <section className="error" role="alert">
          <p>{recommendationErrorLabel(locale, view.failure?.code)}</p>
          {control(copy.retry, "secondary", () => void act("review"))}
        </section>
      ) : view.step === copy.questions.length ? (
        <section className="panel">
          <h2>{copy.reviewTitle}</h2>
          <p className="hint">{copy.reviewHint}</p>
          <dl className="review">
            {copy.questions.map((question) => (
              <div key={question.key}>
                <dt>{question.title}</dt>
                <dd>{question.options.find((option) => option.value === view.answers[question.key])?.label ?? "—"}</dd>
              </div>
            ))}
          </dl>
          <div className="actions">
            {control(copy.back, "secondary", () => void act("back"))}
            {control(copy.confirm, "primary", () => void act("recommend"))}
          </div>
        </section>
      ) : (
        <Question view={view} locale={locale} disabled={busy || readOnly} act={act} />
      )}
      {readOnlyBar}
    </>
  );
}

function Question({ view, locale, disabled, act }: {
  view: OnboardingView;
  locale: Locale;
  disabled: boolean;
  act: (action: string, payload?: Record<string, unknown>) => Promise<void>;
}) {
  const copy = copies[locale];
  const question = copy.questions[view.step];
  return (
    <section className="panel">
      <div className="progress"><i style={{ width: `${((view.step + 1) / copy.questions.length) * 100}%` }} /></div>
      <p className="step">{copy.progress.replace("{{current}}", String(view.step + 1))}</p>
      <h2>{question.title}</h2>
      <p className="hint">{question.hint}</p>
      <div className="choices">
        {question.options.map((option) => (
          <button
            key={String(option.value)}
            type="button"
            className="choice"
            aria-pressed={view.answers[question.key] === option.value}
            disabled={disabled}
            onClick={() => void act("answer", { key: question.key, value: option.value })}
          >
            <strong>{option.label}</strong>
            <span>{option.hint}</span>
          </button>
        ))}
      </div>
      {view.step > 0 && (
        <button type="button" className="back" disabled={disabled} onClick={() => void act("back")}>{copy.back}</button>
      )}
    </section>
  );
}
