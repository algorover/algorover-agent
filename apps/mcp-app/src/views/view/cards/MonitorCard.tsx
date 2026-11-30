import { EMPTY_VALUE, fill, formatDecimal, formatQuantity, formatExactDecimal, formatPercentValue, marketName, stopReviewFacts, stopReviewOf, marketList } from "@algorover/ui-kit";
import { canGoFullscreen } from "../../../bridge/host.js";
import { DashboardAction } from "../../../components/DashboardAction.js";
import { tradingAccountTarget } from "../../../model/dashboard.js";
import { localName, num, row, rows, str, unavailableCode } from "../../../model/presented.js";
import { Facts, Metrics, signedAmount, StatusChip, timeText, unavailableText, type CardContext } from "../parts.js";

function exactSignedAmount(value: unknown, currency: unknown): string {
  if (typeof value !== "string") return signedAmount(value, currency);
  const amount = formatExactDecimal(value);
  if (amount === EMPTY_VALUE) return EMPTY_VALUE;
  const zero = /^[+]?0*(?:\.0*)?(?:e[+-]?\d+)?$/i.test(amount);
  return `${/^[+-]/.test(amount) || zero ? "" : "+"}${amount} ${str(currency)}`.trim();
}

function isNegativeAmount(value: unknown): boolean {
  return typeof value === "number" ? Number.isFinite(value) && value < 0 : formatExactDecimal(value).startsWith("-");
}

export function MonitorCard({ host, locale, copy, view, handle, canAct }: CardContext) {
  const words = copy.monitor;
  const state = view.state;
  const instance = row(state.instance);
  const market = row(state.market);
  const mode = str(state.mode);
  const stop = row(state.stop);
  const header = (
    <header className="card-head">
      <h1>{localName(instance.display_names, locale) || str(instance.display_name) || str(state.instance_id)}</h1>
      <span className={mode === "live" ? "chip live" : "chip"}>{words.mode[mode] ?? mode} · {str(state.venue)}</span>
      <StatusChip status={view.status} label={words.status[view.status] ?? view.status} />
    </header>
  );
  if (view.status === "unavailable") return <>{header}<p className="notice">{unavailableText(unavailableCode(view), copy)}</p></>;

  const stopActions = rows(instance.actions).filter((action) => str(action.operation) === "trading.instance.stop" && action.blocked !== true);
  const policies = new Set(stopActions.map((action) => str(action.stop_policy) || "keep"));
  // The strategy stopped and the exchange holds its close orders (a closed session): a stop that keeps
  // positions now only cancels those orders, and the button says so.
  const closePending = str(instance.actual_state) === "stopped" && str(instance.reason) === "close_pending";
  const baseline = row(state.baseline);
  const dydxDemo = str(state.venue).toUpperCase() === "DYDX" && mode === "demo";
  const displayNumber = (value: unknown, digits = 2) => dydxDemo ? formatExactDecimal(value, digits) : formatDecimal(num(value), digits);
  // A quantity with what it counts (coins, or contracts shown as coins); plain when the Runtime gave no unit.
  const displayQuantity = (item: Record<string, unknown>) =>
    formatQuantity(item.quantity, item.quantity_unit, { locale, format: (value) => displayNumber(value, 8) });
  const displayAmount = (value: unknown, currency: unknown) => dydxDemo ? exactSignedAmount(value, currency) : signedAmount(value, currency);
  const isNegative = (value: unknown) => dydxDemo ? isNegativeAmount(value) : (num(value) ?? 0) < 0;
  // On dYdX demo, while reconciliation is unfinished or the market snapshot is missing, an empty list is not a confirmed flat account.
  const positionsUnknown = dydxDemo && (market.stale === true || market.reconcile_healthy !== true);
  // Until a valid open-order snapshot arrives, null must not be read as an empty array.
  const ordersUnknown = dydxDemo && !Array.isArray(state.orders);
  // A basket with one restricted market names that market; the mode alone would read as the whole strategy.
  const restrictions = rows(instance.risk_restrictions);
  const marketCount = Array.isArray(instance.instruments) ? instance.instruments.length : 0;
  const riskMode = str(instance.risk_mode);
  const riskText = !riskMode || riskMode === "normal" ? ""
    : restrictions.length > 0 && restrictions.length < marketCount
      ? ["halted", "reduce_only"].map((mode) => {
        const scopes = restrictions.filter((item) => str(item.mode) === mode).map((item) => str(item.scope));
        return scopes.length ? `${words.risk[mode] ?? mode} (${marketList(scopes)})` : "";
      }).filter(Boolean).join(" · ")
      : words.risk[riskMode] ?? riskMode;
  return (
    <>
      {header}
      <p className="subtitle">
        {[words.actual[str(instance.actual_state)] ?? str(instance.actual_state),
          riskText,
          str(instance.since) ? fill(words.since, { time: timeText(instance.since, locale) }) : ""].filter(Boolean).join(" · ")}
      </p>
      <Metrics items={[
        ...rows(market.unrealized).map((item) => ({ label: `${words.unrealized} (${str(item.currency)})`, value: displayAmount(item.amount, ""), negative: isNegative(item.amount) })),
        ...rows(market.realized).map((item) => ({ label: `${words.realized} (${str(item.currency)})`, value: displayAmount(item.amount, ""), negative: isNegative(item.amount) })),
        { label: words.startingEquity, value: formatDecimal(num(instance.starting_equity)) },
      ]} />
      {closePending && <p className="notice">{words.closePending}</p>}
      {market.node_running === false && <p className="notice">{words.disconnected}</p>}
      {market.stale === true && <p className="notice">{words.stale}</p>}

      <section className="group">
        <h2>{words.positions}</h2>
        {rows(market.positions).length ? (
          <ul className="rows">
            {rows(market.positions).map((position, index) => (
              <li key={`${str(position.instrument_id)}-${index}`}>
                <b>{marketName(str(position.instrument_id))}</b> {str(position.side)} {displayQuantity(position)}
                {displayNumber(position.avg_px_open, 8) !== EMPTY_VALUE && <> @ {displayNumber(position.avg_px_open, 8)}</>}
                {displayNumber(position.unrealized_pnl) !== EMPTY_VALUE && (
                  <span className={isNegative(position.unrealized_pnl) ? "negative" : "positive"}> {displayAmount(position.unrealized_pnl, position.currency)}</span>
                )}
              </li>
            ))}
          </ul>
        ) : <p className="detail">{positionsUnknown ? copy.common.unknown : copy.common.none}</p>}
      </section>

      <section className="group">
        <h2>{words.orders}</h2>
        {rows(state.orders).length ? (
          <ul className="rows">
            {rows(state.orders).map((order, index) => (
              <li key={`${str(order.instrument_id)}-${index}`}>
                <b>{marketName(str(order.instrument_id))}</b> {str(order.side)} {str(order.order_type)} {displayQuantity(order)}
                {displayNumber(order.price, 8) !== EMPTY_VALUE && <> @ {displayNumber(order.price, 8)}</>}
                {order.reduce_only === true && <> ({words.reduceOnly})</>}
              </li>
            ))}
          </ul>
        ) : <p className="detail">{ordersUnknown ? copy.common.unknown : copy.common.none}</p>}
      </section>

      {rows(state.events).length > 0 && (
        <section className="group">
          <h2>{words.events}</h2>
          <ul className="rows events">
            {[...rows(state.events)].reverse().map((event) => (
              <li key={str(event.seq)}>
                <span className="time">{timeText(event.ts, locale)}</span> {words.eventTypes[str(event.type)] ?? str(event.type)}
                {" "}{Object.entries(row(event.facts)).map(([key, value]) => key === "instrument_id" ? marketName(str(value)) : str(value)).join(" ")}
              </li>
            ))}
          </ul>
        </section>
      )}

      <p className="detail">
        {words.baseline}: {Object.keys(baseline).length
          ? fill(words.baselineFacts, { facts: [
            `${copy.backtest.metrics.return_pct} ${formatPercentValue(num(row(baseline.metrics).return_pct))}`,
            `${copy.backtest.metrics.max_drawdown_pct} ${formatPercentValue(num(row(baseline.metrics).max_drawdown_pct))}`,
            `${copy.backtest.metrics.sharpe} ${formatDecimal(num(row(baseline.metrics).sharpe))}`].join(" · ") })
          : words.noBaseline}
      </p>
      {str(market.updated_at) && <p className="detail">{fill(words.updated, { time: timeText(market.updated_at, locale) })}</p>}

      {Object.keys(stop).length > 0 ? <StopPanel context={{ host, locale, copy, view, handle, canAct }} /> : canAct && policies.size > 0 && (
        <div className="actions">
          {policies.has("keep") && (
            <button type="button" className="secondary" disabled={handle.busy} onClick={() => void handle.act("stop_request", { policy: "keep" })}>{closePending ? words.cancelClose : words.stopKeep}</button>
          )}
          {policies.has("flatten") && (
            <button type="button" className="secondary danger" disabled={handle.busy} onClick={() => void handle.act("stop_request", { policy: "flatten" })}>{words.stopFlatten}</button>
          )}
        </div>
      )}
      <div className="actions">
        <button type="button" className="secondary" disabled={handle.busy} onClick={() => void handle.read()}>{copy.common.refresh}</button>
        {canGoFullscreen(host) && (
          <button type="button" className="secondary" onClick={() => void host?.requestDisplayMode?.({ mode: "fullscreen" })}>{copy.common.fullscreen}</button>
        )}
      </div>
      <DashboardAction host={host} locale={locale} target={tradingAccountTarget(str(state.venue), mode, str(state.instance_id)) ?? { kind: "page", page: "live" }} label={words.dashboard} />
    </>
  );
}

function StopPanel({ context }: { context: CardContext }) {
  const { locale, copy, view, handle, canAct } = context;
  const words = copy.monitor;
  const stop = row(view.state.stop);
  const stopState = str(stop.state);
  const review = stopReviewOf(stop.details);
  const facts = review ? stopReviewFacts(review, { locale }) : null;
  const flatten = str(stop.policy) === "flatten";
  if (stopState === "failed" && !str(stop.result_ref)) {
    return <p className="notice" role="alert">{fill(words.stopFailed, { code: str(stop.error) })}</p>;
  }
  if (stopState !== "available") {
    const outcome = row(stop.outcome);
    const text = stopState === "failed" ? fill(words.stopFailed, { code: str(outcome.failure_code) })
      : words.stopState[stopState] ?? stopState;
    return <p className={stopState === "resolved" ? "status state-resolved" : "notice"} role="status">{text}</p>;
  }
  return (
    <section className="group review" aria-label={words.review}>
      <h2>{words.review}</h2>
      {facts && (
        <>
          <p>{facts.effect}</p>
          <Facts items={[
            [facts.labels.positions, facts.positions.length ? facts.positions.join("；") : facts.labels.none],
            [facts.labels.orders, facts.orders.length ? facts.orders.join("；") : facts.labels.none],
          ]} />
          {facts.warnings.map((warning) => <p key={warning} className="notice">{warning}</p>)}
        </>
      )}
      {str(stop.expires_at) && <p className="detail">{fill(words.expires, { time: timeText(stop.expires_at, locale) })}</p>}
      {canAct && (
        <div className="actions">
          <button type="button" className={flatten ? "primary danger" : "primary"} disabled={handle.busy}
            onClick={() => void handle.act("stop_confirm")}>{flatten ? words.confirmFlatten : words.confirmKeep}</button>
          <button type="button" className="secondary" disabled={handle.busy} onClick={() => void handle.act("stop_cancel")}>{words.cancel}</button>
        </div>
      )}
    </section>
  );
}
