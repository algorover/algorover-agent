import { normalizeLocale } from "../locale";
import { venueDisplayName } from "../venueNames";

const COPY = {
  "zh-CN": { fixed_backtest_fee: "固定回测手续费假设，非账户实际费率", disabled: "执行客户端尚未实现，仅支持历史回测", funding_excluded: "未计资金费", existing_margin_model: "使用现有回测保证金模型", gateway_public_instrument_rate: "网关公开费率回测假设，非账户实际费率", maker: "挂单", taker: "吃单", instrument_metadata: "品种元数据", user_override: "用户覆盖" },
  "zh-TW": { fixed_backtest_fee: "固定回測手續費假設，非帳戶實際費率", disabled: "執行客戶端尚未實作，僅支援歷史回測", funding_excluded: "未計資金費", existing_margin_model: "使用現有回測保證金模型", gateway_public_instrument_rate: "閘道公開費率回測假設，非帳戶實際費率", maker: "掛單", taker: "吃單", instrument_metadata: "品種中繼資料", user_override: "使用者覆寫" },
  en: { fixed_backtest_fee: "Fixed backtest fee assumption, not actual account fees", disabled: "Execution client is not implemented; historical backtests only", funding_excluded: "Funding excluded", existing_margin_model: "Uses the existing backtest margin model", gateway_public_instrument_rate: "Gateway public fee assumption, not actual account fees", maker: "Maker", taker: "Taker", instrument_metadata: "Instrument metadata", user_override: "User override" },
  ko: { fixed_backtest_fee: "고정 백테스트 수수료 가정이며 실제 계정 수수료가 아님", disabled: "실행 클라이언트 미구현: 과거 데이터 백테스트만 지원", funding_excluded: "펀딩 비용 미포함", existing_margin_model: "기존 백테스트 증거금 모델 사용", gateway_public_instrument_rate: "게이트웨이 공개 수수료 가정이며 실제 계정 수수료가 아님", maker: "메이커", taker: "테이커", instrument_metadata: "상품 메타데이터", user_override: "사용자 설정" },
};

export const backtestAssumptionCopy = (locale: string) => COPY[normalizeLocale(locale)];

export function BacktestAssumptions({ locale, assumptions, fees, venues }: { locale: string; assumptions?: unknown; fees?: unknown; venues?: unknown }) {
  const copy = backtestAssumptionCopy(locale);
  const notes = Array.isArray(assumptions) ? assumptions.filter((value): value is "funding_excluded" | "existing_margin_model" | "gateway_public_instrument_rate" | "fixed_backtest_fee" =>
    ["funding_excluded", "existing_margin_model", "gateway_public_instrument_rate", "fixed_backtest_fee"].includes(value)) : [];
  const rows = Array.isArray(fees) ? fees.filter((value): value is Record<string, unknown> => value !== null && typeof value === "object") : [];
  // Fees come from the run record; the current configuration is not used to infer those of an old backtest. Old per-instrument records take precedence, so nothing is shown twice.
  const venueRows = !rows.length && Array.isArray(venues) ? venues.filter((value): value is Record<string, unknown> => value !== null && typeof value === "object") : [];
  if (!notes.length && !rows.length && !venueRows.length) return null;
  const source = (value: unknown) => value === "user_override" ? copy.user_override : value === "instrument_metadata" ? copy.instrument_metadata : "—";
  const rate = (value: unknown) => typeof value === "number" && Number.isFinite(value) ? `${value} bps` : "—";
  return <div>
    {notes.length > 0 && <p>{notes.map((key) => copy[key]).join(" · ")}</p>}
    {venueRows.map((venue, index) => <p key={index}>
      {venueDisplayName(String(venue.adapter ?? ""))} · {copy.maker}: {rate(venue.maker_fee_bps)} · {copy.taker}: {rate(venue.taker_fee_bps)}
    </p>)}
    {rows.map((fee, index) => <p key={`${String(fee.instrument_id)}-${index}`}>
      {String(fee.instrument_id ?? "")} · {copy.maker}: {rate(fee.maker_fee_bps)} ({source(fee.maker_source)}) · {copy.taker}: {rate(fee.taker_fee_bps)} ({source(fee.taker_source)})
    </p>)}
  </div>;
}
