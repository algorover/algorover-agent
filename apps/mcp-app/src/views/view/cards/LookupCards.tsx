import { fill, formatCompactUsd, formatDecimal, formatPercentValue } from "@algorover/ui-kit";
import { DashboardAction } from "../../../components/DashboardAction.js";
import { num, row, rows, str, unavailableCode } from "../../../model/presented.js";
import { Metrics, unavailableText, type CardContext } from "../parts.js";

const PAGE_SIZE = 5;
const SORTS = ["return", "drawdown", "sharpe", "published"] as const;
const SHA = /^[0-9a-f]{64}$/;

function StrategyItem({ context, item, extra }: { context: CardContext; item: Record<string, unknown>; extra?: string }) {
  const { host, locale, copy } = context;
  const sha = str(item.content_sha256);
  const access = copy.leaderboard.access;
  return (
    <li className="strategy">
      <div className="strategy-head">
        <b>{str(item.name) || str(item.slug)}</b> <span className="detail">v{str(item.version)}</span>
        {str(item.access_mode) === "redeem_code" && <span className="chip redeem">{access.redeemCode}</span>}
        {str(item.access_mode) === "redeem_code" && item.entitled === true && <span className="chip unlocked">{access.unlocked}</span>}
        {str(item.risk_profile) && <span className="chip">{copy.leaderboard.risk[str(item.risk_profile)] ?? str(item.risk_profile)}</span>}
        {extra && <span className="chip">{extra}</span>}
      </div>
      {str(item.summary) && <p className="detail">{str(item.summary)}</p>}
      <Metrics items={[
        { label: copy.backtest.metrics.return_pct, value: formatPercentValue(num(item.return_pct)), negative: (num(item.return_pct) ?? 0) < 0 },
        { label: copy.backtest.metrics.max_drawdown_pct, value: formatPercentValue(num(item.max_drawdown_pct)) },
        { label: copy.backtest.metrics.sharpe, value: formatDecimal(num(item.sharpe)) },
        { label: copy.glossary.terms.capacity_usd[0], value: num(item.capacity_usd) !== null ? formatCompactUsd(num(item.capacity_usd), locale) : "—" },
      ]} />
      {SHA.test(sha) && str(item.version) && (
        <DashboardAction host={host} locale={locale} target={{ kind: "strategy", slug: str(item.slug), version: str(item.version), content_sha256: sha }} />
      )}
    </li>
  );
}

export function LeaderboardCard(context: CardContext) {
  const { copy, view, handle, canAct } = context;
  const words = copy.leaderboard;
  const state = view.state;
  if (view.status === "unavailable") return <><h1>{words.title}</h1><p className="notice">{unavailableText(unavailableCode(view), copy)}</p></>;
  const page = num(state.page) ?? 1;
  const total = num(state.total);
  const pages = total === null ? page : Math.max(1, Math.ceil(total / PAGE_SIZE));
  const strategies = rows(state.strategies);
  const access = str(state.access);
  const title = access === "redeem_code" || access === "open" ? fill(words.access.title[access], { total: total ?? "—" }) : words.title;
  const redeemShown = access === "redeem_code" || strategies.some((item) => str(item.access_mode) === "redeem_code");
  return (
    <>
      <header className="card-head"><h1>{title}</h1></header>
      <div className="chips" role="group">
        {SORTS.map((sort) => (
          <button key={sort} type="button" className={str(state.sort) === sort ? "chip selected" : "chip"} aria-pressed={str(state.sort) === sort}
            disabled={!canAct || handle.busy} onClick={() => void handle.act("page", { page: 1, sort })}>{words.sorts[sort]}</button>
        ))}
      </div>
      {strategies.length ? (
        <ol className="strategies" start={(page - 1) * PAGE_SIZE + 1}>
          {strategies.map((item) => <StrategyItem key={`${str(item.slug)}@${str(item.version)}`} context={context} item={item} />)}
        </ol>
      ) : <p className="detail">{words.empty}</p>}
      <div className="pager">
        <button type="button" className="secondary" disabled={!canAct || handle.busy || page <= 1}
          onClick={() => void handle.act("page", { page: page - 1 })}>{words.previous}</button>
        <span>{fill(words.page, { page, pages })}</span>
        <button type="button" className="secondary" disabled={!canAct || handle.busy || page >= pages}
          onClick={() => void handle.act("page", { page: page + 1 })}>{words.next}</button>
      </div>
      <p className="detail">{words.note}</p>
      {redeemShown && <p className="detail">{words.access.note}</p>}
    </>
  );
}

export function InstalledCard(context: CardContext) {
  const { copy, view, handle, canAct } = context;
  const words = copy.installed;
  if (view.status === "unavailable") return <><h1>{words.title}</h1><p className="notice">{unavailableText(unavailableCode(view), copy)}</p></>;
  const strategies = rows(view.state.strategies);
  return (
    <>
      <header className="card-head"><h1>{words.title}</h1></header>
      {strategies.length ? (
        <ul className="strategies">
          {strategies.map((item) => {
            const custom = row(item.custom);
            return <StrategyItem key={`${str(item.slug)}@${str(item.version)}`} context={context} item={item}
              extra={str(custom.id) ? fill(words.custom, { label: str(custom.label), revision: str(custom.revision) }) : undefined} />;
          })}
        </ul>
      ) : <p className="detail">{words.empty}</p>}
      {canAct && <button type="button" className="secondary" disabled={handle.busy} onClick={() => void handle.act("refresh")}>{copy.common.refresh}</button>}
    </>
  );
}

export function GlossaryCard({ copy, view }: CardContext) {
  const terms = copy.glossary.terms;
  const metrics = Array.isArray(view.state.metrics) ? view.state.metrics.map(str).filter((name) => terms[name]) : [];
  return (
    <>
      <header className="card-head"><h1>{copy.glossary.title}</h1></header>
      <dl className="glossary">
        {metrics.map((name) => [<dt key={`${name}-t`}>{terms[name][0]}</dt>, <dd key={`${name}-d`}>{terms[name][1]}</dd>])}
      </dl>
    </>
  );
}
