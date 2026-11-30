import { fill, formatDecimal, formatPercentValue, parseTaskStages, taskNoRun, taskReadAt, taskRunDetail, TaskStages } from "@algorover/ui-kit";
import { localName, num, row, rows, str, type Row } from "../../../model/presented.js";
import { Facts, timeText, type CardContext } from "../parts.js";

const TIMELINE = 8;

export function TaskCard({ locale, copy, view, handle, canAct }: CardContext) {
  const words = copy.task;
  const state = view.state;
  const strategy = row(state.strategy);
  const projection = row(state.projection);
  const run = row(projection.latest_run);
  const instance = row(row(state.steps).instance);
  const instanceState = row(projection.instance);
  const recommendation = rows(row(state.recommendation).cards);
  const history = rows(state.history);
  const timeline = [...rows(state.timeline)].reverse().slice(0, TIMELINE);
  const named = (item: Row) => {
    const slug = str(item.slug);
    const version = str(item.version);
    const name = localName(row(projection.names)[slug], locale);
    if (!name) return `${slug}@${version || "?"}`;
    return slug.startsWith("custom-") || !version ? name : `${name} ${version}`;
  };
  return (
    <>
      <header className="card-head"><h1>{words.title}</h1></header>
      <TaskStages stages={parseTaskStages(state.stages)} locale={locale} />
      {!Object.keys(strategy).length && <p className="subtitle">{words.noStrategy}</p>}
      <Facts items={[
        [words.strategy, Object.keys(strategy).length ? named(strategy) : ""],
        [words.recommendation, recommendation.map(named).join(" · ")],
        [words.latestRun, Object.keys(run).length ? [
          `${copy.backtest.metrics.return_pct} ${formatPercentValue(num(row(run.metrics).return_pct))}`,
          `${copy.backtest.metrics.max_drawdown_pct} ${formatPercentValue(num(row(run.metrics).max_drawdown_pct))}`,
          `${copy.backtest.metrics.sharpe} ${formatDecimal(num(row(run.metrics).sharpe))}`,
          taskRunDetail(run, locale)].filter(Boolean).join(" · ") : taskNoRun(projection, strategy.version, locale)],
        [words.instance, str(instance.instance_id) ? `${str(instance.instance_id)} · ${str(instance.venue)} ${copy.monitor.mode[str(instance.mode)] ?? str(instance.mode)}${
          str(instanceState.actual_state) ? ` · ${fill(words.instanceState, {
            state: copy.monitor.actual[str(instanceState.actual_state)] ?? str(instanceState.actual_state),
            risk: copy.monitor.risk[str(instanceState.risk_mode)] ?? str(instanceState.risk_mode) })}` : ""}` : ""],
      ]} />
      {projection.signed_in === false && <p className="notice">{words.signedOut}</p>}
      {taskReadAt(projection.read_at, locale) && <p className="detail">{taskReadAt(projection.read_at, locale)}</p>}
      {history.length > 0 && (
        <p className="detail">{fill(words.history, { strategies: history.map(named).join(", ") })}</p>
      )}
      {timeline.length > 0 && (
        <section className="group">
          <h2>{words.timeline}</h2>
          <ul className="rows events">
            {timeline.map((entry, index) => (
              <li key={`${str(entry.at)}-${index}`}>
                <span className="time">{timeText(entry.at, locale)}</span> {words.events[str(entry.type)] ?? str(entry.type)}
                {str(entry.source) === "dashboard" ? words.dashboardSource : ""}
                {" "}{[str(entry.type) === "recommendation_opened" && str(entry.slug) && named(entry),
                  str(entry.job_ref), str(entry.configuration) && `${str(entry.configuration)} r${str(entry.revision)}`,
                  str(entry.prepared_ref), str(entry.instance_id)].filter(Boolean).join(" ")}
              </li>
            ))}
          </ul>
        </section>
      )}
      <div className="actions">
        {canAct && <button type="button" className="secondary" disabled={handle.busy} onClick={() => void handle.act("refresh").then(handle.read)}>{copy.common.refresh}</button>}
      </div>
    </>
  );
}
