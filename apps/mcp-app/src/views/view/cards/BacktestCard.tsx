import { BacktestAssumptions, fill, formatDecimal, formatFraction, formatPercentValue, marketName, venueDisplayName, marketList } from "@algorover/ui-kit";
import { DashboardAction } from "../../../components/DashboardAction.js";
import { localName, num, row, str, unavailableCode } from "../../../model/presented.js";
import { dateText, EquitySparkline, Facts, Metrics, StatusChip, unavailableText, type CardContext } from "../parts.js";

const NETWORK_CODES = new Set(["market_data_network_unreachable", "market_data_access_restricted"]);
/** The exchange answered 401 to the data download: the saved API key is the thing to check, not the network. */
const CREDENTIAL_CODE = "market_data_authentication_failed";

export function BacktestCard({ host, locale, copy, view, handle, canAct }: CardContext) {
  const words = copy.backtest;
  const state = view.state;
  const job = row(state.job);
  const failure = row(job.failure);
  const result = row(state.result);
  const status = view.status;
  const running = ["queued", "running", "cancelling"].includes(status);
  // The name the Dashboard shows (a custom revision: source name, label, rN); the identifier when there is none.
  const strategy = localName(result.display_names, locale) || str(result.strategy).replace(/_/g, "-");
  const hasInstrumentFees = Array.isArray(result.instrument_fees) && result.instrument_fees.length > 0;
  return (
    <>
      <header className="card-head">
        <h1>{words.title}{strategy ? ` · ${strategy}` : ""}</h1>
        <StatusChip status={status} label={words.status[status] ?? status} />
      </header>
      {status === "unavailable" && <p className="notice">{unavailableText(unavailableCode(view), copy)}</p>}
      {running && <Progress view={view} words={words} />}
      {running && canAct && status !== "cancelling" && str(state.job_ref) && (
        <button type="button" className="secondary" disabled={handle.busy} onClick={() => void handle.act("cancel")}>{words.cancel}</button>
      )}
      {status === "failed" && (
        <div className="status state-failed" role="alert">
          <p>{fill(words.failed, { code: str(failure.code) })}</p>
          {NETWORK_CODES.has(str(failure.code)) && <p className="detail">{fill(words.venueHint, { venue: venueDisplayName(str(failure.venue)) })}</p>}
          {str(failure.code) === CREDENTIAL_CODE && <p className="detail">{fill(words.credentialHint, { venue: venueDisplayName(str(failure.venue)) })}</p>}
          {str(failure.diagnostic_id) && <p className="detail">{fill(words.diagnostic, { id: str(failure.diagnostic_id) })}</p>}
        </div>
      )}
      {str(state.result_error) && <p className="notice">{fill(words.resultError, { code: str(state.result_error) })}</p>}
      {Object.keys(result).length > 0 && (
        <>
          <p className="honest">{words.honest}</p>
          <BacktestAssumptions locale={locale} assumptions={result.assumptions} fees={result.instrument_fees} />
          <Metrics items={[
            { label: words.metrics.return_pct, value: formatPercentValue(num(row(result.metrics).return_pct)), negative: (num(row(result.metrics).return_pct) ?? 0) < 0 },
            { label: words.metrics.annualized_return_pct, value: formatPercentValue(num(row(result.metrics).annualized_return_pct)) },
            { label: words.metrics.max_drawdown_pct, value: formatPercentValue(num(row(result.metrics).max_drawdown_pct)) },
            { label: words.metrics.sharpe, value: formatDecimal(num(row(result.metrics).sharpe)) },
          ]} />
          <EquitySparkline points={result.equity} label={words.chart} />
          <Facts items={[
            [words.window, row(result.period).start ? `${dateText(row(result.period).start, locale)} – ${dateText(row(result.period).end, locale)}` : ""],
            [words.capital, num(result.starting_balance) !== null ? `${formatDecimal(num(result.starting_balance))} ${str(result.base_currency)}`.trim() : ""],
            [words.fees, !hasInstrumentFees && Object.keys(row(result.fees)).length ? fill(words.feeValue, {
              maker: formatDecimal(num(row(result.fees).maker_bps)), taker: formatDecimal(num(row(result.fees).taker_bps)) }) : ""],
            [words.leverage, num(result.leverage) !== null ? `${formatDecimal(num(result.leverage))}×` : ""],
            [words.markets, Array.isArray(result.markets) ? marketList(result.markets.map((item) => str(item))) : ""],
            [words.configuration, row(result.configuration).name ? `${str(row(result.configuration).name)} r${str(row(result.configuration).revision)}` : str(result.preset)],
            [words.metrics.win_rate, num(row(result.metrics).win_rate) !== null ? formatFraction(num(row(result.metrics).win_rate), locale) : ""],
            [words.metrics.positions, num(row(result.metrics).positions) !== null ? String(num(row(result.metrics).positions)) : ""],
            [words.metrics.profit_factor, num(row(result.metrics).profit_factor) !== null ? formatDecimal(num(row(result.metrics).profit_factor)) : ""],
          ]} />
          {str(state.profile) === "live" && (
            <DashboardAction host={host} locale={locale} target={{ kind: "page", page: "strategies" }} label={words.dashboard} />
          )}
        </>
      )}
    </>
  );
}

function Progress({ view, words }: { view: CardContext["view"]; words: CardContext["copy"]["backtest"] }) {
  const progress = row(row(view.state.job).progress);
  const done = num(progress.completed_units) ?? 0;
  const total = Math.max(num(progress.total_units) ?? 1, 1);
  const stage = str(progress.stage);
  const parameters = row(progress.parameters);
  const detail = [str(parameters.instrument) ? marketName(str(parameters.instrument)) : "",
    num(parameters.done) !== null && num(parameters.total) !== null ? `${num(parameters.done)}/${num(parameters.total)}` : ""].filter(Boolean).join(" · ");
  return (
    <div className="progress">
      <div className="progress-bar" role="progressbar" aria-valuemin={0} aria-valuemax={total} aria-valuenow={done}>
        <span style={{ width: `${Math.round((done / total) * 100)}%` }} />
      </div>
      {/* The step under way: units already done plus the current one. */}
      <p className="detail">{[words.stages[stage] ?? stage, fill(words.progress, { done: Math.min(done + 1, total), total }), detail]
        .filter(Boolean).join(" · ")}</p>
    </div>
  );
}
