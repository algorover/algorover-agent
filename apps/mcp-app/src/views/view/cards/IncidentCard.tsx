import { fill } from "@algorover/ui-kit";
import { DashboardAction } from "../../../components/DashboardAction.js";
import { tradingAccountTarget } from "../../../model/dashboard.js";
import { row, rows, str, unavailableCode } from "../../../model/presented.js";
import { Facts, StatusChip, timeText, unavailableText, type CardContext } from "../parts.js";

const LIST_HOURS = 72;

export function IncidentCard({ host, locale, copy, view, handle, canAct }: CardContext) {
  const words = copy.incident;
  const state = view.state;
  const explanation = row(state.explanation);
  const failures = rows(state.failures);
  const header = (
    <header className="card-head">
      <h1>{words.title}</h1>
      <StatusChip status={view.status} label={view.status === "unavailable" ? copy.backtest.status.unavailable : str(row(explanation.subject).code)} />
    </header>
  );
  if (view.status === "unavailable") return <>{header}<p className="notice">{unavailableText(unavailableCode(view), copy)}</p></>;
  const subject = row(explanation.subject);
  const failure = row(explanation.failure);
  const trading = str(subject.source).startsWith("trading_");
  return (
    <>
      {header}
      {Object.keys(explanation).length > 0 && (
        <>
          <p className="headline">{str(subject.headline) || str(failure.code)}</p>
          <Facts items={[
            [words.kind, str(subject.kind)],
            [words.code, str(failure.code) || str(subject.code)],
            [words.occurred, timeText(subject.occurred_at, locale)],
            [words.strategy, str(subject.strategy)],
            [words.effect, words.effects[str(failure.effect)] ?? str(failure.effect)],
          ]} />
          {str(explanation.effect_guidance) && <p><b>{words.guidance}:</b> {str(explanation.effect_guidance)}</p>}
          {rows(explanation.matches).length ? rows(explanation.matches).map((match, index) => (
            <section key={index} className="group">
              <h2>{str(match.title)} <span className="chip">{words.confidence[str(match.confidence)] ?? str(match.confidence)}</span></h2>
              {str(match.cause) && <p><b>{words.cause}:</b> {str(match.cause)}</p>}
              {Array.isArray(match.actions) && match.actions.length > 0 && (
                <>
                  <p><b>{words.actions}:</b></p>
                  <ol className="steps">{match.actions.map((action) => <li key={str(action)}>{str(action)}</li>)}</ol>
                </>
              )}
              {str(match.verify) && <p className="detail"><b>{words.verify}:</b> {str(match.verify)}</p>}
            </section>
          )) : <p className="notice">{words.noMatch}</p>}
          {str(failure.diagnostic_id) && <p className="detail">{fill(copy.backtest.diagnostic, { id: str(failure.diagnostic_id) })}</p>}
          {Array.isArray(explanation.gaps) && explanation.gaps.length > 0 && (
            <p className="detail">{fill(words.gaps, { gaps: explanation.gaps.map(str).join(", ") })}</p>
          )}
        </>
      )}
      {failures.length > 0 && (
        <section className="group">
          <h2>{fill(words.listTitle, { hours: LIST_HOURS })}</h2>
          <ul className="rows">
            {failures.map((item) => (
              <li key={str(item.reference)} className={str(item.reference) === str(state.reference) ? "selected" : undefined}>
                <span className="time">{timeText(item.occurred_at, locale)}</span> {str(item.headline) || str(item.code) || str(item.kind)}
                {canAct && str(item.reference) !== str(state.reference) && (
                  <button type="button" className="link" disabled={handle.busy}
                    onClick={() => void handle.act("select", { reference: str(item.reference) })}>{words.pick}</button>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}
      {Object.keys(explanation).length === 0 && failures.length === 0 && <p className="detail">{words.empty}</p>}
      <p className="detail">{words.readOnlyNote}</p>
      <div className="actions">
        {canAct && <button type="button" className="secondary" disabled={handle.busy} onClick={() => void handle.act("refresh")}>{words.recheck}</button>}
      </div>
      <DashboardAction host={host} locale={locale}
        target={(trading ? tradingAccountTarget(str(subject.venue), str(subject.mode), str(subject.source) === "trading_instance" ? str(subject.job_ref) : "") : null)
          ?? { kind: "page", page: trading ? "live" : "strategies" }}
        label={trading ? copy.monitor.dashboard : copy.configuration.dashboard} />
    </>
  );
}
