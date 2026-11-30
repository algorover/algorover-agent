// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";
import {
  RecommendationCard,
  BacktestAssumptions,
  backtestAssumptionCopy,
  venueDisplayName,
  formatCompactUsd,
  formatDecimal,
  formatFraction,
  formatPercentValue,
  formatQuantity,
  marketList,
  marketName,
  normalizeLocale,
  orderRecommendationCards,
  parseTaskStages,
  preparedConfigurationName,
  preparedIntentFacts,
  preparedIntentOf,
  quantityUnitOf,
  recommendationErrorLabel,
  startEvidenceOf,
  stopReviewFacts,
  stopReviewOf,
  taskNoRun,
  taskReadAt,
  taskRunDetail,
  TaskStages,
  type RecommendationCardData,
} from "./index";
import { renderNode } from "./testing";

const cleanups: Array<() => void> = [];
afterEach(() => cleanups.splice(0).forEach((cleanup) => cleanup()));
const render = (node: Parameters<typeof renderNode>[0]) => {
  const rendered = renderNode(node);
  cleanups.push(rendered.unmount);
  return rendered.container;
};

const fullCard: RecommendationCardData = {
  role: "best_fit", slug: "trend-alpha", version: "1.2.0", name: "Trend Alpha", summary: "A bounded trend strategy.",
  match_score: 81.5, risk_level: "balanced",
  matched_reasons: ["HOLDING_PERIOD_MATCHED", "UNIVERSE_MATCHED", "DIRECTION_MATCHED", "LEVERAGE_HEADROOM"],
  tradeoffs: ["DRAWDOWN_ABOVE_PREFERENCE"], warnings: ["BACKTEST_NOT_FUTURE_PERFORMANCE"],
  strategy_profile: { assets: ["BTC", "ETH"], capacity_usd: 250000, capacity_as_of: "2026-09-01", benchmark_directionality: "long_short", required_leverage: 2 },
  evidence: { return_pct: 31.25, max_drawdown_pct: 7.5, sharpe: 1.4, median_holding_minutes: 90, trades_per_30d: 12.345,
    max_consecutive_losses: 4, worst_trade_pct: 2.25, closed_positions: 40, benchmark_start: "2025-07-01", benchmark_end: "2026-07-01" },
};

describe("RecommendationCard", () => {
  it("shows the same facts Dashboard showed, with the return labelled by what it measures", () => {
    const container = render(<RecommendationCard card={fullCard} locale="zh-CN" actions={<button type="button">安装</button>} />);
    expect(container.querySelector(".recommendation-card.role-best_fit")).not.toBeNull();
    expect(container.querySelector(".recommendation-role")?.textContent).toBe("最适合");
    expect(container.querySelector(".recommendation-card-head b")?.textContent).toBe("匹配度 81.5/100");
    expect([...container.querySelectorAll(".marketplace-meta span")].map((node) => node.textContent)).toEqual(["v1.2.0", "BTC · ETH", "均衡"]);
    const evidence = [...container.querySelectorAll(".recommendation-evidence div")].map((node) => node.textContent);
    // return_pct covers the evidence window; it is not annualized.
    expect(evidence).toEqual(["收益率（证据窗口）31.25%", "最大回撤7.5%", "夏普率1.4"]);
    const details = Object.fromEntries([...container.querySelectorAll(".recommendation-details div")].map((node) =>
      [node.querySelector("dt")?.textContent, node.querySelector("dd")?.textContent]));
    expect(details).toMatchObject({ 持仓中位数: "90 分钟", "每 30 天交易": "12.35", 最大连续亏损: "4", 最差单笔: "2.25%", 交易方向: "多空", 所需杠杆: "2×", 已平仓仓位: "40" });
    expect(details.估算容量).toContain("发布者估算 · 2026-09-01");
    expect([...container.querySelectorAll("section h4")].map((node) => node.textContent)).toEqual(["匹配依据", "需要权衡"]);
    expect(container.querySelectorAll("section:first-of-type li")).toHaveLength(3);  // at most three reasons
    expect(container.querySelector(".recommendation-warnings li")?.textContent).toBe("回测不代表未来表现");
    expect(container.querySelector(".capacity-note")?.textContent).toBe("容量为发布者估算，并非保证。");
    expect(container.querySelector("button")?.textContent).toBe("安装");
  });

  it("labels an annualized return as annualized", () => {
    const container = render(<RecommendationCard card={{ ...fullCard, evidence: { ...fullCard.evidence, annualized_return_pct: 18.2 } }} locale="en" />);
    expect(container.querySelector(".recommendation-evidence div")?.textContent).toBe("Return (annualized)18.2%");
  });

  it("renders a card stored before the detailed evidence existed, and folds details in compact cards", () => {
    const core: RecommendationCardData = { role: "safer", slug: "steady-beta", version: "0.2.2", name: "Steady", summary: "s",
      match_score: 70, evidence: { return_pct: -3, max_drawdown_pct: 4, sharpe: -0.2 } };
    const container = render(<RecommendationCard card={core} locale="ko" density="compact" />);
    expect(container.querySelector(".recommendation-details")).toBeNull();
    expect(container.querySelector(".capacity-note")).toBeNull();
    expect(container.querySelector("section")).toBeNull();
    expect(container.querySelector(".recommendation-card-compact")).not.toBeNull();
    const compactFull = render(<RecommendationCard card={fullCard} locale="en" density="compact" />);
    expect(compactFull.querySelector("details.recommendation-more summary")?.textContent).toBe("More evidence");
    expect(compactFull.querySelector("details .recommendation-details")).not.toBeNull();
  });

  it("orders cards safer, best fit, more aggressive whatever the owner's order", () => {
    const cards = [{ role: "best_fit" as const }, { role: "more_aggressive" as const }, { role: "safer" as const }];
    expect(orderRecommendationCards(cards).map((card) => card.role)).toEqual(["safer", "best_fit", "more_aggressive"]);
  });
});

describe("formatting and words", () => {
  it("formats values the way every surface shows them", () => {
    expect(formatDecimal(12.5)).toBe("12.5");
    expect(formatDecimal(12.345)).toBe("12.35");
    expect(formatDecimal(null)).toBe("—");
    expect(formatDecimal(Number.NaN)).toBe("—");
    expect(formatPercentValue(-3)).toBe("-3%");
    expect(formatFraction(0.5, "en")).toBe("50%");
    expect(formatCompactUsd(250000, "en")).toBe("$250K");
    expect(marketName("BTCUSDT-PERP.BINANCE")).toBe("BTCUSDT Perp");
    expect(marketName("ETH-USDT-SWAP.OKX")).toBe("ETH-USDT Swap");
    expect(marketName(null)).toBe("—");
    // A basket: each instrument once (a market per bar type repeats it), the tail as a count.
    expect(marketList(["BTCUSDT-PERP.BINANCE", "BTCUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE"])).toBe("BTCUSDT Perp · ETHUSDT Perp");
    expect(marketList(["A.X", "B.X", "C.X", "D.X"], 2)).toBe("A · B · +2");
    expect(marketList([])).toBe("");
  });

  it("reads host language tags as one of the four languages", () => {
    expect(normalizeLocale("zh-Hans-CN")).toBe("zh-CN");
    expect(normalizeLocale("zh-HK")).toBe("zh-TW");
    expect(normalizeLocale("zh-Hant")).toBe("zh-TW");
    expect(normalizeLocale("ko-KR")).toBe("ko");
    expect(normalizeLocale("fr")).toBe("en");
    expect(normalizeLocale(undefined)).toBe("en");
  });

  it("words a recommendation failure whatever its case, never as an empty catalog for unknown codes", () => {
    expect(recommendationErrorLabel("zh-CN", "rate_limited")).toBe("推荐请求过于频繁，请稍后重试。");
    expect(recommendationErrorLabel("zh-CN", "RATE_LIMITED")).toBe("推荐请求过于频繁，请稍后重试。");
    expect(recommendationErrorLabel("en", "catalog_coverage_insufficient")).toMatch(/Not enough matching strategies/);
    for (const code of ["owner_internal_failure", "interrupted", "toString", "", null, undefined]) {
      expect(recommendationErrorLabel("zh-CN", code)).toBe("本次推荐暂未完成，请稍后重试。");
    }
  });
});

describe("prepared intent facts", () => {
  const details = {
    kind: "trading_prepared_intent",
    prepared: {
      prepared_ref: "pi_abcdefghijklmnopqrst", mode: "live", venue: "BINANCE",
      summary: { display_name: "Netting DCA 1.2.0", strategy: "netting-dca", version: "1.2.0", preset: "default", order_multiplier: 5 },
      plan: {
        instruments: [{ instrument_id: "BTCUSDT-PERP.BINANCE", bar_types: ["BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"], leverage: 3, leverage_control: "set_and_verify" }],
        max_total_exposure_fraction: 0.5, starting_capital_policy: "exchange_account_total_at_start_v1",
        notices: [{ code: "position_mode_unverified", parameters: { venue: "BINANCE" } }, { code: "new_notice_code" }],
      },
    },
  };

  it("lists what the engine froze, in the reader's language", () => {
    const prepared = preparedIntentOf(details);
    expect(prepared).not.toBeNull();
    const result = preparedIntentFacts(prepared!, { locale: "zh-CN" });
    expect(Object.fromEntries(result.facts.map((fact) => [fact.label, fact.value]))).toEqual({
      策略: "Netting DCA 1.2.0", 配置: "default", 交易所: "BINANCE", 模式: "实盘", 市场: "BTCUSDT Perp",
      "K 线": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", 下单倍数: "5×", 最大总敞口: "50%", 初始资金: "策略启动时交易所账户的总余额",
    });
    expect(result.warnings).toEqual(["无法读取 BINANCE 账户当前是单向还是双向。若与本策略要求不符，交易所会在下单时拒绝。", "new_notice_code"]);
    expect(result.live).toBe(true);
  });

  it("says a cash account runs at 1× and what the order multiplier does there (V4.1 UP-04)", () => {
    const cash = {
      ...details.prepared, venue: "UPBIT",
      summary: { ...details.prepared.summary, order_multiplier: 10 },
      plan: {
        instruments: [{ instrument_id: "BTC-USDT.UPBIT", bar_types: [], leverage: 1, leverage_control: "cash" }],
        notices: [{ code: "cash_account_order_multiplier", parameters: { venue: "UPBIT", multiplier: 10 } }],
      },
    };
    expect(preparedIntentFacts(cash, { locale: "zh-CN" }).warnings).toEqual([
      "UPBIT 是现货现金账户，不能借款，实际杠杆为 1 倍。下单倍数 10× 只放大每笔下单金额；超过可用余额的订单会被交易所拒绝。"]);
    expect(preparedIntentFacts(cash, { locale: "en" }).warnings[0]).toMatch(/^UPBIT trades from a cash spot account .* multiplier 10×/);
  });

  it("names the saved configuration and its revision, and the base preset only when it differs", () => {
    const withSummary = (changes: Record<string, unknown>) => ({ ...details.prepared, summary: { ...details.prepared.summary, ...changes } });
    const zh = (prepared: ReturnType<typeof withSummary>) =>
      Object.fromEntries(preparedIntentFacts(prepared, { locale: "zh-CN" }).facts.map((fact) => [fact.label, fact.value]));
    const saved = withSummary({ configuration: { name: "api-1445-binance", revision: 1 } });
    expect(preparedConfigurationName(saved)).toBe("api-1445-binance r1");
    expect(zh(saved)).toMatchObject({ 配置: "api-1445-binance r1", 基础预设: "default" });
    expect(zh(withSummary({ configuration: { name: "default", revision: 2 } }))).toMatchObject({ 配置: "default r2" });
    expect(zh(withSummary({ configuration: { name: "default", revision: 2 } }))).not.toHaveProperty("基础预设");
    expect(preparedConfigurationName(withSummary({ configuration: { name: "default", revision: 0 } }))).toBe("default");
    // A start without a saved configuration runs the preset itself.
    expect(preparedConfigurationName(withSummary({ configuration: null }))).toBe("default");
    expect(zh(withSummary({ configuration: null }))).not.toHaveProperty("基础预设");
    const en = preparedIntentFacts(saved, { locale: "en" }).facts;
    expect(en.find((fact) => fact.key === "basePreset")).toEqual({ key: "basePreset", label: "Base preset", value: "default" });
  });

  it("shows a package's multi-market declaration: the signal-only markets and the opening rule", () => {
    const prepared = { ...details.prepared, plan: { ...details.prepared.plan,
      multi_market: { signal_instruments: ["ETHUSDT-PERP.BINANCE"], opening_requires: "all_markets" } } };
    const facts = Object.fromEntries(preparedIntentFacts(prepared, { locale: "zh-CN" }).facts.map((fact) => [fact.key, fact.value]));
    expect(facts.signalMarkets).toBe("ETHUSDT Perp");
    expect(facts.openingRule).toContain("所有市场都不开新仓");
    // own_market (the default rule) and a start without the declaration add nothing.
    const own = { ...prepared, plan: { ...prepared.plan, multi_market: { signal_instruments: [], opening_requires: "own_market" } } };
    const keys = (value: typeof prepared) => preparedIntentFacts(value, { locale: "en" }).facts.map((fact) => fact.key);
    expect(keys(own)).toEqual(keys(details.prepared as typeof prepared));
  });

  it("names the strategy as the page knows it, and ignores confirmations without a frozen intent", () => {
    const result = preparedIntentFacts(preparedIntentOf(details)!, { locale: "en", strategyName: "Trend Alpha" });
    expect(result.facts[0]).toEqual({ key: "strategy", label: "Strategy", value: "Trend Alpha 1.2.0" });
    expect(preparedIntentOf({ kind: "other" })).toBeNull();
    expect(preparedIntentOf(null)).toBeNull();
  });

  it("shows the frozen dYdX account, delegated signer and subaccount in all locales", () => {
    const prepared = { ...details.prepared, venue: "DYDX", summary: { ...details.prepared.summary,
      dydx_account: { wallet_address: "dydx1account", signer_address: "dydx1signer", subaccount: 0 } } };
    for (const [locale, walletLabel, signerLabel] of [
      ["zh-CN", "账户钱包地址", "签名钱包地址"], ["zh-TW", "帳戶錢包地址", "簽名錢包地址"],
      ["en", "Account wallet", "Signing wallet"], ["ko", "계정 지갑 주소", "서명 지갑 주소"],
    ] as const) {
      const facts = preparedIntentFacts(prepared, { locale }).facts;
      expect(facts.find((fact) => fact.key === "wallet")).toEqual({ key: "wallet", label: walletLabel, value: "dydx1account" });
      expect(facts.find((fact) => fact.key === "signer")).toEqual({ key: "signer", label: signerLabel, value: "dydx1signer" });
      expect(facts.find((fact) => fact.key === "subaccount")?.value).toBe("0");
    }
    expect(preparedIntentFacts(details.prepared, { locale: "en" }).facts.some((fact) => fact.key === "signer")).toBe(false);
  });

  it("never presents exchange leverage as an order multiplier when it is unavailable", () => {
    for (const order_multiplier of [undefined, null, 0, -1, Number.NaN, Number.POSITIVE_INFINITY]) {
      const prepared = { ...details.prepared, summary: { leverage: 3, order_multiplier } };
      expect(preparedIntentFacts(prepared, { locale: "zh-CN" }).facts.some((fact) => fact.key === "leverage")).toBe(false);
    }
  });
});

describe("start evidence and API key advice", () => {
  const prepared = { mode: "demo", venue: "BINANCE", summary: { strategy: "trend-alpha", version: "1.2.0" } };

  it("puts the newest local backtest beside the intent, labelled by its window", () => {
    const evidence = startEvidenceOf({ kind: "trading_prepared_intent", prepared, evidence: { run_ref: "r1", metrics: { return_pct: 4.5, annualized_return_pct: 30, max_drawdown_pct: 2, sharpe: 1.25 } } });
    const facts = preparedIntentFacts(prepared, { locale: "zh-CN", evidence });
    expect(facts.facts.find((fact) => fact.key === "evidence")?.value).toBe("回测窗口收益 4.5% · 最大回撤 2% · 夏普 1.25（历史模拟，不代表未来）");
    expect(facts.safety).toBe("请使用没有提现权限的交易所 API Key；AlgoRover 从不需要提现。");
    // No local backtest of this version: no evidence line rather than a sentence saying so.
    expect(preparedIntentFacts(prepared, { locale: "en", evidence: null }).facts.some((fact) => fact.key === "evidence")).toBe(false);
    // A confirmation from before evidence existed shows no evidence line at all.
    expect(startEvidenceOf({ kind: "trading_prepared_intent", prepared })).toBeUndefined();
    expect(preparedIntentFacts(prepared, { locale: "en" }).facts.some((fact) => fact.key === "evidence")).toBe(false);
  });

  it("names the exchange the backtest ran on and warns when it is not the exchange of this start", () => {
    const metrics = { return_pct: -1.18, max_drawdown_pct: 6.47, sharpe: -0.22 };
    const evidenceOf = (venue: string | null | undefined, locale: "en" | "zh-CN" | "zh-TW" | "ko", run = prepared) =>
      preparedIntentFacts(run, { locale, evidence: startEvidenceOf({ kind: "trading_prepared_intent", prepared: run, evidence: { run_ref: "r1", venue, metrics } }) })
        .facts.find((fact) => fact.key === "evidence")?.value;
    const okx = { ...prepared, venue: "OKX" };
    // Same exchange: the venue is shown, without a warning.
    expect(evidenceOf("okx", "en", okx)).toBe("Return over its window -1.18% · max drawdown 6.47% · Sharpe -0.22 (historical, not a forecast) · Backtest exchange: OKX");
    // Another exchange: say so in every language, naming both exchanges.
    expect(evidenceOf("GATEIO", "en", okx)).toContain("Backtested on GATEIO, not on OKX (this run's exchange): this is not a OKX result");
    expect(evidenceOf("GATEIO", "zh-CN", okx)).toContain("回测在 GATEIO 上运行，与本次运行的 OKX 不同");
    expect(evidenceOf("GATEIO", "zh-TW", okx)).toContain("回測在 GATEIO 上執行，與本次運行的 OKX 不同");
    expect(evidenceOf("GATEIO", "ko", okx)).toContain("GATEIO");
    expect(evidenceOf("GATEIO", "ko", okx)).toContain("OKX");
    // A backtest whose exchange is unknown (an older record) keeps the plain metrics line.
    expect(evidenceOf(null, "en", okx)).toBe("Return over its window -1.18% · max drawdown 6.47% · Sharpe -0.22 (historical, not a forecast)");
    expect(evidenceOf(undefined, "en", okx)).not.toContain("exchange");
  });
});

describe("quantity units", () => {
  const plain = (value: unknown) => formatDecimal(typeof value === "number" ? value : typeof value === "string" && value !== "" ? Number(value) : null, 8);
  const contract = { kind: "contract", unit: "ETH", multiplier: "0.1" };

  it("names the coin a coin quantity counts", () => {
    expect(formatQuantity("130835.9", { kind: "coin", unit: "SUI" }, { locale: "zh-CN", format: plain })).toBe("130835.9 SUI");
    expect(formatQuantity("1500", { kind: "coin", unit: "1000PEPE" }, { locale: "en", format: plain })).toBe("1500 1000PEPE");
  });

  it("shows a contract quantity in coins first and keeps the contract count", () => {
    // 514.75 contracts of 0.1 ETH: read as 514.75 ETH it would be ten times the position.
    expect(formatQuantity("514.75", contract, { locale: "zh-CN", format: plain })).toBe("51.475 ETH（514.75 张）");
    expect(formatQuantity("514.75", contract, { locale: "zh-TW", format: plain })).toBe("51.475 ETH（514.75 張）");
    expect(formatQuantity(514.75, contract, { locale: "en", format: plain })).toBe("51.475 ETH (514.75 contracts)");
    expect(formatQuantity("3", { kind: "contract", unit: "BTC", multiplier: "0.0001" }, { locale: "ko", format: plain })).toBe("0.0003 BTC (3 계약)");
  });

  it("says contracts or shares when no coin amount exists", () => {
    expect(formatQuantity("25", { kind: "contract" }, { locale: "zh-CN", format: plain })).toBe("25 张");
    expect(formatQuantity("25", { kind: "contract", unit: "ETH", multiplier: "0" }, { locale: "en", format: plain })).toBe("25 contracts");
    expect(formatQuantity("100", { kind: "share" }, { locale: "zh-CN", format: plain })).toBe("100 股");
    expect(formatQuantity("100", { kind: "share" }, { locale: "en", format: plain })).toBe("100 shares");
  });

  it("leaves the number plain without a usable unit, and a missing quantity a dash", () => {
    for (const unit of [undefined, null, "coin", {}, { kind: "lot" }, { kind: "coin" }, []]) {
      expect(formatQuantity("0.5", unit, { locale: "en", format: plain })).toBe("0.5");
    }
    expect(formatQuantity(null, contract, { locale: "en", format: plain })).toBe("—");
    expect(quantityUnitOf({ kind: "coin", unit: "ETH", multiplier: "0.1" })).toEqual({ kind: "coin", unit: "ETH" });
  });
});

describe("stop review", () => {
  const details = {
    kind: "trading_stop_review", operation: "stop", stop_policy: "flatten", venue: "BINANCE", mode: "live", complete: false, prices_known: false,
    positions: [{ instrument_id: "BTCUSDT-PERP.BINANCE", side: "LONG", quantity: 0.01, unrealized_pnl: -2.5, currency: "USDT" }],
    open_orders: [{ instrument_id: "BTCUSDT-PERP.BINANCE", side: "SELL", order_type: "LIMIT", quantity: 0.01, price: 65000, reduce_only: true }],
  };

  it("says what the command does and lists exactly what it touches", () => {
    const review = stopReviewOf(details);
    expect(review).not.toBeNull();
    const facts = stopReviewFacts(review!, { locale: "zh-CN" });
    expect(facts.effect).toBe("撤销策略的挂单，按市价平掉它的全部持仓（只减仓），然后停止。");
    expect(facts.closes).toBe(true);
    expect(facts.positions).toEqual(["BTCUSDT Perp 多 0.01 · -2.5 USDT"]);
    expect(facts.orders).toEqual(["BTCUSDT Perp 卖 limit 0.01 @ 65000 (只减仓)"]);
    expect(facts.warnings).toEqual(["账户的部分信息暂时读取不到，确认前请先在 Dashboard 查看。", "策略未连接交易所，价格和未实现盈亏暂时未知。"]);
    const kept = stopReviewFacts({ ...review!, stop_policy: "keep", complete: true, prices_known: true }, { locale: "en" });
    expect(kept.closes).toBe(false);
    expect(kept.warnings).toEqual([]);
    expect(kept.effect).toContain("Positions and their protective orders stay");
    // The same keep-stop on a strategy that stopped while the exchange holds its close orders only cancels them.
    const cancel = stopReviewFacts({ ...review!, stop_policy: "keep", instance: { instance_id: "si_1", actual_reason: "close_pending" } },
      { locale: "zh-CN" });
    expect(cancel.effect).toBe("策略已经停止。撤销交易所里尚未成交的平仓单，持仓保留；撤单经交易所确认后显示为持仓已保留。");
    expect(cancel.closes).toBe(false);
    expect(stopReviewOf({ kind: "trading_prepared_intent" })).toBeNull();
    expect(stopReviewOf({ ...details, operation: "delete" })).toBeNull();
  });

  it("says what a position's and an order's quantity counts", () => {
    const unit = { kind: "contract", unit: "ETH", multiplier: "0.1" };
    const review = stopReviewOf({
      kind: "trading_stop_review", operation: "stop", stop_policy: "flatten", venue: "OKX", mode: "live",
      positions: [{ instrument_id: "ETH-USDT-SWAP.OKX", side: "SHORT", quantity: "514.75", quantity_unit: unit },
        { instrument_id: "SUIUSDT-PERP.BINANCE", side: "LONG", quantity: "130835.9", quantity_unit: { kind: "coin", unit: "SUI" } }],
      open_orders: [{ instrument_id: "ETH-USDT-SWAP.OKX", side: "BUY", order_type: "LIMIT", quantity: "10", price: "1800", quantity_unit: unit }],
    });
    const facts = stopReviewFacts(review!, { locale: "zh-CN" });
    expect(facts.positions).toEqual(["ETH-USDT Swap 空 51.475 ETH（514.75 张）", "SUIUSDT Perp 多 130835.9 SUI"]);
    expect(facts.orders).toEqual(["ETH-USDT Swap 买 limit 1 ETH（10 张） @ 1800"]);
    expect(stopReviewFacts(review!, { locale: "en" }).positions[0]).toBe("ETH-USDT Swap Short 51.475 ETH (514.75 contracts)");
  });

  it("prints decimal strings from the exchange read, and a dash only when a size was not read", () => {
    const review = stopReviewOf({
      kind: "trading_stop_review", operation: "stop", stop_policy: "flatten",
      positions: [
        { instrument_id: "ETHUSDT-LINEAR.BYBIT", side: "SHORT", quantity: "0.01", unrealized_pnl: "-1.25", currency: "USDT" },
        { instrument_id: "ETHUSDT-LINEAR.BYBIT", side: "LONG", quantity: "0.01", unrealized_pnl: "0.5", currency: "USDT" },
        { instrument_id: "ETHUSDT-LINEAR.BYBIT", side: "LONG", quantity: null },
        { instrument_id: "ETHUSDT-LINEAR.BYBIT", side: "SHORT", quantity: "" },
      ],
      open_orders: [{ instrument_id: "ETHUSDT-LINEAR.BYBIT", side: "SELL", order_type: "LIMIT", quantity: "0.02", price: "3500.5", reduce_only: true }],
    });
    const facts = stopReviewFacts(review!, { locale: "zh-CN" });
    expect(facts.positions).toEqual([
      "ETHUSDT-LINEAR 空 0.01 · -1.25 USDT",
      "ETHUSDT-LINEAR 多 0.01 · +0.5 USDT",
      "ETHUSDT-LINEAR 多 —",
      "ETHUSDT-LINEAR 空 —",
    ]);
    expect(facts.orders).toEqual(["ETHUSDT-LINEAR 卖 limit 0.02 @ 3500.5 (只减仓)"]);
  });

  it("does not present unread account data as an empty position or order list", () => {
    const empty = stopReviewOf({ ...details, positions: [], open_orders: [] })!;
    for (const [locale, unknown, none] of [
      ["zh-CN", "未知", "无"], ["zh-TW", "未知", "無"],
      ["en", "Unknown", "None"], ["ko", "알 수 없음", "없음"],
    ] as const) {
      expect(stopReviewFacts(empty, { locale }).labels.none).toBe(unknown);
      expect(stopReviewFacts({ ...empty, complete: true }, { locale }).labels.none).toBe(none);
      expect(stopReviewFacts({ ...empty, complete: undefined }, { locale }).labels.none).toBe(none);
    }
  });

  it("preserves exact decimal strings and rejects non-decimal values in a stop review", () => {
    const review = stopReviewOf({ ...details, venue: "DYDX", mode: "demo", complete: true,
      positions: [
        { instrument_id: "BTC-USD-PERP.DYDX", side: "LONG", quantity: "0.1234567890123456789", unrealized_pnl: "1.000000000000000001", currency: "USDC" },
        { instrument_id: "ETH-USD-PERP.DYDX", side: "SHORT", quantity: "1e-20", unrealized_pnl: "-0.000000000000000001", currency: "USDC" },
        { instrument_id: "SOL-USD-PERP.DYDX", side: "LONG", quantity: "NaN", unrealized_pnl: "Infinity" },
        { instrument_id: "XRP-USD-PERP.DYDX", side: "LONG", quantity: "1e129", unrealized_pnl: "1".repeat(129) },
      ], open_orders: [{ instrument_id: "BTC-USD-PERP.DYDX", side: "BUY", order_type: "LIMIT", quantity: "0", price: "12345.000000000000001" },
        { instrument_id: "ETH-USD-PERP.DYDX", side: "SELL", order_type: "LIMIT", quantity: "1x", price: "-Infinity" }] })!;
    const facts = stopReviewFacts(review, { locale: "en" });
    expect(facts.positions).toEqual([
      "BTC-USD Perp Long 0.1234567890123456789 · +1.000000000000000001 USDC",
      "ETH-USD Perp Short 1e-20 · -0.000000000000000001 USDC", "SOL-USD Perp Long —", "XRP-USD Perp Long —",
    ]);
    expect(facts.orders).toEqual(["BTC-USD Perp Buy limit 0 @ 12345.000000000000001", "ETH-USD Perp Sell limit"]);
    const numeric = stopReviewOf({ ...details, positions: [{ instrument_id: "BTCUSDT-PERP.BINANCE", side: "LONG", quantity: 0.01,
      unrealized_pnl: -0.001, currency: "USDT" }], open_orders: [] })!;
    expect(stopReviewFacts(numeric, { locale: "en" }).positions).toEqual(["BTCUSDT Perp Long 0.01 · 0 USDT"]);
    const otherVenue = stopReviewOf({ ...details, positions: [{ instrument_id: "BTCUSDT-PERP.BINANCE", side: "LONG", quantity: "0.01",
      unrealized_pnl: "1", currency: "USDT" }], open_orders: [] })!;
    expect(stopReviewFacts(otherVenue, { locale: "en" }).positions).toEqual(["BTCUSDT Perp Long 0.01 · +1 USDT"]);
  });
});

describe("task stages", () => {
  it("shows each stage with its status and marks the current one", () => {
    const stages = parseTaskStages([{ stage: "needs", status: "done" }, { stage: "recommend", status: "current" }, { stage: "backtest", status: "todo" }]);
    const container = render(<TaskStages stages={stages} locale="zh-CN" />);
    expect([...container.querySelectorAll(".task-stage")].map((node) => [node.textContent, node.className])).toEqual([
      ["了解需求", "task-stage status-done"], ["选定策略", "task-stage status-current"], ["回测", "task-stage status-todo"]]);
    expect(container.querySelector("[aria-current=step]")?.textContent).toBe("选定策略");
    expect(parseTaskStages([{ stage: "deploy", status: "done" }])).toEqual([]);
    expect(parseTaskStages("x")).toEqual([]);
  });

  it("names the latest backtest's window and finish time, and when the task last read it", () => {
    const finished = new Date("2026-10-17T17:58:30Z").toLocaleString("zh-CN", { dateStyle: "short", timeStyle: "short" });
    expect(taskRunDetail({ period_days: 30, completed_at: "2026-10-17T17:58:30Z" }, "zh-CN")).toBe(`30 天回测 · ${finished} 完成`);
    expect(taskRunDetail({ period_days: 90 }, "en")).toBe("90-day backtest");
    expect(taskRunDetail({ period_days: 0, completed_at: "not a time" }, "ko")).toBe("");
    expect(taskRunDetail({}, "zh-TW")).toBe("");
    expect(taskReadAt("2026-10-17T18:02:00Z", "zh-TW")).toBe(
      `讀取於 ${new Date("2026-10-17T18:02:00Z").toLocaleString("zh-TW", { dateStyle: "short", timeStyle: "short" })}`);
    expect(taskReadAt(null, "en")).toBe("");
  });

  it("says a version has no local backtest only when the runs were read and none is of it (EP-AI-003)", () => {
    expect(taskNoRun({ latest_run: null }, "1.1.2", "zh-CN")).toBe("1.1.2 还没有本地回测");
    expect(taskNoRun({ latest_run: null }, "1.1.2", "en")).toBe("No local backtest of 1.1.2 yet");
    expect(taskNoRun({}, "1.1.2", "zh-CN")).toBe("");  // not read: say nothing
    expect(taskNoRun({ latest_run: { run_ref: "r" } }, "1.1.2", "zh-CN")).toBe("");
  });
});


describe("BacktestAssumptions", () => {
  it("keeps old records blank and separates native fees from overrides", () => {
    expect(render(<BacktestAssumptions locale="en" />).textContent).toBe("");
    const container = render(<BacktestAssumptions locale="zh-CN" assumptions={["funding_excluded", "existing_margin_model", "gateway_public_instrument_rate"]} fees={[
      { instrument_id: "BTC.COINBASE_INTL", maker_fee_bps: 1.5, taker_fee_bps: 3.5, maker_source: "instrument_metadata", taker_source: "instrument_metadata" },
      { instrument_id: "ETH.COINBASE_INTL", maker_fee_bps: 0, taker_fee_bps: 5, maker_source: "user_override", taker_source: "user_override" },
    ]} />);
    expect(container.textContent).toContain("未计资金费");
    expect(container.textContent).toContain("非账户实际费率");
    expect(container.textContent).toContain("1.5 bps (品种元数据)");
    expect(container.textContent).toContain("0 bps (用户覆盖)");
    expect(container.textContent).toContain("ETH.COINBASE_INTL");
  });
  it("shows fixed venue fees without requiring per-instrument fields", () => {
    const container = render(<BacktestAssumptions locale="zh-CN" assumptions={["fixed_backtest_fee"]} venues={[
      { adapter: "COINBASE_INTL", maker_fee_bps: 0, taker_fee_bps: 6 },
    ]} />);
    expect(container.textContent).toContain("固定回测手续费假设");
    expect(container.textContent).toContain("COINBASE · 挂单: 0 bps · 吃单: 6 bps");
    expect(container.textContent).not.toContain("品种元数据");
  });
  it("has fixed fee assumptions, venue names and trading denial in all product languages", () => {
    for (const locale of ["en", "zh-CN", "zh-TW", "ko"]) {
      expect(backtestAssumptionCopy(locale).fixed_backtest_fee).toBeTruthy();
      expect(backtestAssumptionCopy(locale).disabled).toBeTruthy();
      expect(venueDisplayName("COINBASE_INTL")).toBe("COINBASE");
    }
  });
});
