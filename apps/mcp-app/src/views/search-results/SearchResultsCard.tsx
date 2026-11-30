import { useEffect } from "react";
import type { UiLocale } from "@algorover/ui-kit";
import { appLog } from "../../bridge/host.js";
import type { CardProps } from "../../bridge/shell.js";
import { DashboardAction } from "../../components/DashboardAction.js";
import { parseSearchEnvelope, type SearchEnvelope, type SearchStrategy } from "../../model/search-results.js";

// Direct Discover V2 presentation: every strategy the owner returned, once, in owner order, with
// its backtest snapshot. The card never ranks, truncates beyond the requested limit, or invents
// an equity curve; the full history and a new backtest are the Dashboard's.

const copies = {
  en: {
    eyebrow: "Strategy discovery", title: "Search results", singleTitle: "Recommended strategy",
    empty: "No strategy matched the current search.", unavailable: "Strategy results could not be displayed.",
    loading: "Preparing strategy results…",
    query: "Search intent", recommended: "recommended strategy",
    caveat: "Search notes", results: "results", more: "more available",
    backtest: "Backtest snapshot", cumulative: "Cumulative return", annualized: "Annualized return",
    drawdown: "Max drawdown", sharpe: "Sharpe", capacity: "Capacity", compatibility: "Compatibility",
    warning: "Warning", historyHint: "Open Dashboard for the full equity history and to run another backtest.",
    redeemCode: "Invite-only", unlocked: "Unlocked",
    redeemHint: "An authorized Pro Trader provides the redeem code; redeem it in Dashboard.",
  },
  "zh-CN": {
    eyebrow: "策略搜索", title: "搜索结果", singleTitle: "推荐策略",
    empty: "当前搜索没有匹配的策略。", unavailable: "策略结果暂时无法展示。",
    loading: "正在整理策略结果…",
    query: "搜索意图", recommended: "个推荐策略",
    caveat: "搜索提示", results: "个结果", more: "还有更多",
    backtest: "回测快照", cumulative: "累计收益", annualized: "年化收益",
    drawdown: "最大回撤", sharpe: "Sharpe", capacity: "容量", compatibility: "兼容性",
    warning: "提示", historyHint: "在 Dashboard 查看完整权益历史并运行新的回测。",
    redeemCode: "达人策略", unlocked: "已解锁",
    redeemHint: "兑换码由授权策略达人提供，请在 Dashboard 中兑换。",
  },
  "zh-TW": {
    eyebrow: "策略搜尋", title: "搜尋結果", singleTitle: "推薦策略",
    empty: "目前搜尋沒有符合的策略。", unavailable: "策略結果暫時無法顯示。",
    loading: "正在整理策略結果…",
    query: "搜尋意圖", recommended: "個推薦策略",
    caveat: "搜尋提示", results: "個結果", more: "還有更多",
    backtest: "回測快照", cumulative: "累計收益", annualized: "年化收益",
    drawdown: "最大回撤", sharpe: "Sharpe", capacity: "容量", compatibility: "相容性",
    warning: "提示", historyHint: "在 Dashboard 查看完整權益歷史並執行新的回測。",
    redeemCode: "達人策略", unlocked: "已解鎖",
    redeemHint: "兌換碼由授權策略達人提供，請在 Dashboard 中兌換。",
  },
  ko: {
    eyebrow: "전략 검색", title: "검색 결과", singleTitle: "추천 전략",
    empty: "현재 검색과 일치하는 전략이 없습니다.", unavailable: "전략 결과를 표시할 수 없습니다.",
    loading: "전략 결과를 준비하는 중…",
    query: "검색 의도", recommended: "추천 전략",
    caveat: "검색 메모", results: "개 결과", more: "더 있음",
    backtest: "백테스트 요약", cumulative: "누적 수익률", annualized: "연환산 수익률",
    drawdown: "최대 낙폭", sharpe: "Sharpe", capacity: "수용 규모", compatibility: "호환성",
    warning: "주의", historyHint: "Dashboard에서 전체 자산 곡선을 확인하고 새 백테스트를 실행하세요.",
    redeemCode: "전문가 전략", unlocked: "잠금 해제됨",
    redeemHint: "교환 코드는 공인 전략 전문가가 제공하며, Dashboard에서 교환하세요.",
  },
} as const;

function StrategyCard({ strategy, locale, host }: { strategy: SearchStrategy; locale: UiLocale; host: CardProps["host"] }) {
  const copy = copies[locale];
  const metrics: Array<[string, number | null, string]> = [
    [copy.annualized, strategy.metrics.annualized_return_pct, "%"],
    [copy.cumulative, strategy.metrics.cumulative_return_pct, "%"],
    [copy.drawdown, strategy.metrics.max_drawdown_pct, "%"],
    [copy.sharpe, strategy.metrics.sharpe, ""],
  ];
  const compatibility = [
    ...strategy.compatibility.assets,
    ...strategy.compatibility.venues,
    ...strategy.compatibility.timeframes,
  ].filter(Boolean);
  const redeem = strategy.access?.mode === "redeem_code";
  const unlocked = redeem && strategy.access?.entitled === true;
  return (
    <article className={redeem ? "strategy-card redeem-card" : "strategy-card"}>
      <div className="strategy-content">
        <div className="strategy-identity">
          <h2>{strategy.name}</h2>
          <span className="strategy-version">v{strategy.version}</span>
          {redeem && <span className="access-badge redeem-badge">{copy.redeemCode}</span>}
          {unlocked && <span className="access-badge unlocked-badge">{copy.unlocked}</span>}
        </div>
        <p className="strategy-summary">{strategy.summary}</p>
        <section className="performance-panel">
          <h3 className="panel-label">{copy.backtest}</h3>
          <dl className="metric-strip">
            {metrics.map(([label, value, suffix]) => (
              <div className="metric" key={label}>
                <dt>{label}</dt>
                <dd>{typeof value === "number" ? `${value.toFixed(2)}${suffix}` : "—"}</dd>
              </div>
            ))}
          </dl>
          <p className="history-hint">{copy.historyHint}</p>
        </section>
        <div className="strategy-facts">
          {compatibility.length > 0 && <p className="fact-line">{copy.compatibility}: {compatibility.join(" · ")}</p>}
          {typeof strategy.metrics.capacity_usd === "number" && (
            <p className="fact-line">{copy.capacity}: {strategy.metrics.capacity_usd.toLocaleString(locale)} USD</p>
          )}
          {strategy.warnings.length > 0 && <p className="fact-line warning-line">{copy.warning}: {strategy.warnings.join(" · ")}</p>}
          {redeem && !unlocked && <p className="fact-line redeem-line">{copy.redeemHint}</p>}
        </div>
      </div>
      <DashboardAction
        host={host}
        locale={locale}
        target={{ kind: "strategy", slug: strategy.slug, version: strategy.version, content_sha256: strategy.content_sha256 }}
      />
    </article>
  );
}

function SearchSummary({ value }: { value: SearchEnvelope }) {
  const copy = copies[value.request.locale];
  const query = typeof value.request.query === "string" ? value.request.query.trim() : "";
  const notes = [...value.result.needs_clarification, ...value.result.unsupported_constraints, ...value.result.relaxed_filters];
  const displayedCount = typeof value.request.limit === "number"
    ? Math.min(value.request.limit, value.result.strategies.length)
    : value.result.strategies.length;
  const resultCount = value.request.limit === 1
    ? `${displayedCount} ${copy.recommended}`
    : `${displayedCount} ${copy.results}${value.result.has_more ? ` · ${copy.more}` : ""}`;
  return (
    <section className="search-summary">
      {query && <p className="query-line">{copy.query}: “{query}”</p>}
      {notes.length > 0 && <p className="query-line search-note">{copy.caveat}: {notes.join(" · ")}</p>}
      <p className="result-count">{resultCount}</p>
    </section>
  );
}

export function SearchResultsCard({ host, toolResult, connectFailed }: CardProps) {
  useEffect(() => {
    if (host === null) return;
    const capabilities = host.getHostCapabilities();
    const version = host.getHostVersion();
    appLog(host, "info", "dashboard_host_ready", {
      host_name: version?.name ?? null,
      host_version: version?.version ?? null,
      server_tools: capabilities?.serverTools !== undefined,
      open_links: capabilities?.openLinks !== undefined,
      message: capabilities?.message !== undefined,
      logging: capabilities?.logging !== undefined,
    });
  }, [host]);

  const envelope = toolResult === null ? null : parseSearchEnvelope(toolResult.structuredContent);
  if (connectFailed || (toolResult !== null && (toolResult.isError === true || envelope === null))) {
    return <section className="state-panel error-state">{copies.en.unavailable}</section>;
  }
  if (envelope === null) {
    return (
      <section className="state-panel loading-state">
        <i className="loading-bar" />
        <p>{copies.en.loading}</p>
      </section>
    );
  }
  const copy = copies[envelope.request.locale];
  // The owner order, at most the requested number.
  const strategies = typeof envelope.request.limit === "number"
    ? envelope.result.strategies.slice(0, envelope.request.limit)
    : envelope.result.strategies;
  return (
    <>
      <header className="page-header">
        <p className="eyebrow">{`AlgoRover Live · ${copy.eyebrow}`}</p>
        <h1>{envelope.request.limit === 1 ? copy.singleTitle : copy.title}</h1>
      </header>
      <SearchSummary value={envelope} />
      {envelope.result.strategies.length === 0 ? (
        <section className="state-panel empty-state">{copy.empty}</section>
      ) : (
        <section className="results-list">
          {strategies.map((strategy) => <StrategyCard key={`${strategy.slug}@${strategy.version}`} strategy={strategy} locale={envelope.request.locale} host={host} />)}
        </section>
      )}
    </>
  );
}
