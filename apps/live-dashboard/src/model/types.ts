import type { QuantityUnit } from "@algorover/ui-kit"
export type Execution = { status?: string; job_id?: string | null; started_at?: string | null; finished_at?: string; error?: { code?: string; message?: string } }
export type Metrics = { pnl_schema_version?: number; total_pnl?: number; unrealized_pnl?: number; return_pct?: number; annualized_return_pct?: number; realized_pnl?: number; max_drawdown_pct?: number; sharpe?: number; positions?: number }
export type PublisherBacktest = { period?: { start?: string; end?: string }; metrics: Pick<Metrics, "annualized_return_pct" | "max_drawdown_pct" | "sharpe"> }
export type Run = { instrument_fees?: unknown; assumptions?: unknown; run_id: string; mode?: string; status?: string; strategy?: { name?: string; preset?: string }; configuration?: { name?: string; revision?: number; sha256?: string }; markets?: { instrument_id?: string }[]; venues?: { base_currency?: string; maker_fee_bps?: number | null; taker_fee_bps?: number | null }[]; metrics?: Metrics; period?: { start?: string; end?: string }; execution?: Execution; settlement_exchange_rate_assumptions?: { venue: string; from_currency: string; to_currency: string; rate: number }[] }
export type Position = { instrument_id?: string; ts_opened?: string; ts_closed?: string; avg_px_open?: string; avg_px_close?: string; entry?: string }
export type MarketSeries = { instrument_id: string; series: { timestamp: string; close: number }[] }
export type Detail = Run & { timeseries?: { timestamp: string; equity: number; close?: number }[]; positions?: Position[]; market_timeseries?: { markets?: MarketSeries[] } }
/** One filled order of a saved backtest run (``backtest.result.fills``); money values are Nautilus strings such as ``0.4 USDT``. */
export type BacktestFill = { order_id: string; ts: string | null; instrument_id: string; side: string | null; order_type: string | null; quantity: string | null; price: string | null; liquidity_side: string | null; fees: string[]; action: "open" | "close" | "reverse" | "adjust"; realized_pnl: string | null
	/** What `quantity` counts (coins, contracts of so many coins, shares); absent or null on a run saved before units were recorded. */
	quantity_unit?: QuantityUnit | null }
export type BacktestFillPage = { items: BacktestFill[]; total: number; has_more: boolean; instruments: string[] }
export type Strategy = { name: string; display_name: string; summary?: string | null; description?: string | null; content_locale: string; presets: string[]; source?: "bundled" | "local" | "marketplace" | "custom"; marketplace?: { slug?: string; version?: string; content_sha256?: string; source?: string } | null; custom?: { id: string; revision: number; label: string; current: boolean }; risk_profile?: "conservative" | "balanced" | "aggressive" | null; capacity_usd?: number | null; assets?: string[]; venue_model?: "single_venue" | "multi_venue" | null; venue_model_supported?: boolean; publisher_backtest?: PublisherBacktest | null }
export type Job = { job_id: string; kind?: string; status: string; error?: string | null; error_code?: string | null; failure?: FailureEnvelope; run_id?: string; message?: string; percent?: number; stage?: string; stage_parameters?: Record<string, string | number>; downloaded_bytes?: number; total_bytes?: number; insolvent?: boolean }
export type PresetConfig = { strategy: Record<string, unknown>; backtest: { days?: number; markets?: Array<Record<string, unknown>>; venues?: Record<string, Record<string, unknown>>; [key: string]: unknown } }
export type CredentialField = { field: string; label: string; environment_variable: string; required: boolean; configured: boolean }
export type CredentialCheckStep = { step: "fields" | "signer" | "rest" | "permissions" | "account_ownership" | "websocket" | "private_subscription"; status: "passed" | "failed" | "skipped"
  /** When skipped, code says why: the check is not implemented, the current environment is not covered, or no permission information was returned; it does not change the check result or the trading gate. */
  code?: string | null
  /** The venue's own name for this step, when it differs from ``step`` (a key of credentials.check.steps). */
  label?: string | null
  venue_code?: string | null; detail?: string | null; elapsed_ms?: number | null; missing?: string[]; account?: string
  /** The exchange's own words for the refusal (redacted), and for a signed request the window sent and how old the request was when answered. */
  venue_message?: string | null; recv_window_ms?: number | null; request_age_ms?: number | null }
export type CredentialCheck = { result: string; mode?: string; checked_at?: string | null; steps: CredentialCheckStep[]
  balances?: Array<{ currency: string; total: string }>; via_proxy?: boolean; via_company_proxy?: boolean
  /** Real account warnings such as funds are still shown as warnings; permissions_unverified only describes what the check covered. */
  warnings?: Array<{ code: string; currency?: string }>
  /** Hyperliquid: the account mode the exchange reported (its ``userAbstraction`` word, e.g. ``unifiedAccount``, ``disabled``), which the warnings were judged under. */
  account_mode?: string
  /** The exchange's API key page, present when the result is fixed there. */
  key_page?: string | null }
export type CredentialVenue = { venue: string; modes: Record<"demo" | "live", CredentialField[]>; checks?: Partial<Record<"demo" | "live", CredentialCheck>>; delete_only?: boolean }
export type AuthState = "checking" | "authenticated" | "unauthenticated" | "unavailable"
export type ExchangeCompatibilitySummary = { assessment_basis: "strategy_logic_only"; runnable: boolean; market_type: string; strategy_logic_compatible_exchanges: string[] }
export type MarketplaceStrategy = { content_sha256?: string; slug: string; name: string; summary: string; description?: string; category?: string; assets?: string[]; venues?: string[]; timeframes?: string[]; assets_json?: string; venues_json?: string; benchmark_venue?: string | null; deployable_venues?: string[]; data_types_json?: string; timeframes_json?: string; version: string; backtest_start?: string; backtest_end?: string; return_pct?: number; annualized_return_pct?: number; max_drawdown_pct?: number; sharpe?: number; risk_profile?: "conservative" | "balanced" | "aggressive"; capacity_usd?: number; recommendation_evidence?: { closed_positions?: number | null; trades_per_30d?: number | null }; exchange_compatibility?: ExchangeCompatibilitySummary; access_mode?: StrategyAccessMode }
/** How a Marketplace strategy is obtained; the browse response carries it only when the page asks for an access view. */
export type StrategyAccessMode = "open" | "redeem_code"
export type CatalogAccessView = "all" | StrategyAccessMode
export type CatalogAccessCounts = Record<CatalogAccessView, number>
export type QuotaPeriod = { limit: number; used: number; resets_at: string }
export type FailureEnvelope = {
  schema: "algorover-failure-v2"; code: string; owner: string; category: string; phase: string
  effect: "known_no_effect" | "applied" | "unknown" | "not_applicable"
  retry: { safe: boolean; advised: boolean; automatic: boolean; after_seconds?: number }
  recovery: { kind: string; [key: string]: unknown } | null
  request_id: string; diagnostic_id: string | null; parameters: Record<string, unknown>
}
export type Installation = { strategy_slug: string; last_installed_version: string; last_recorded_at: string; last_client_installed_at: string; /** The name per language when the strategy is still installed here. */ display_names?: Record<string, string> }
export type AccountUser = { id: string; display_name?: string; email?: string; avatar_url?: string | null }
export type WorkspaceMarket = { instrument_id: string; bar_type: string; venue: string; data_type: string }
export type WorkspaceLeg = {
  id: string
  venue: string
  markets: WorkspaceMarket[]
  base_currency: string
  account_type: string
  oms_type: string
  /** What a backtest on this exchange assumes (keys of the assumption notes); the backend declares it per exchange. */
  backtest_assumptions?: string[]
  defaults: { starting_balance?: number | null; leverage?: number | null; maker_fee_bps?: number | null; taker_fee_bps?: number | null }
  constraints: {
    starting_balance?: { minimum: number; maximum: number }
    leverage_options?: number[]
    fee_bps?: { minimum: number; maximum: number }
  }
}
export type WorkspaceTarget = { id: string; label: string; venue_model: "single_venue" | "multi_venue"; legs: WorkspaceLeg[] }
export type WorkspaceSettings = {
  starting_balances: Record<string, number>
  leverages: Record<string, number>
  maker_fee_bps: Record<string, number | null>
  taker_fee_bps: Record<string, number | null>
  order_fraction?: number
  max_total_exposure_fraction?: number
  max_equivalent_leverage?: number
}
export type WorkspaceParameterDefinition = {
  name: string
  path: string
  role?: string
  description?: string
  value_type?: string
  unit?: string
  constraints?: Record<string, unknown>
}
export type WorkspaceProjection = {
  configuration_recovered?: boolean
  schema_version: 1 | 2
  strategy: { name: string; display_name: string; venue_model: "single_venue" | "multi_venue"; venue_model_supported: boolean }
  configurations: Array<{ name: string; source: "package" | "legacy" | "user_override" | "user_created" }>
  parameter_definitions?: WorkspaceParameterDefinition[]
  strategy_parameters?: Record<string, unknown>
  active_configuration: {
    name: string
    source: "package" | "legacy" | "user_override" | "user_created"
    revision: number
    stale: boolean
    conflicts?: Array<{ field: string; previous: string | number; current: string | number }>
    stored_base_config_sha256?: string | null
    base_preset: string
    base_config_sha256: string
    selected_target_id: string
    targets: WorkspaceTarget[]
    settings: WorkspaceSettings
    constraints: Record<string, WorkspaceLeg["constraints"]>
    locked: { legs: WorkspaceLeg[] }
    sizing?: {
      method: "capital_fraction"
      scope: "single_position"
      defaults: { order_fraction: number; max_total_exposure_fraction: number; max_equivalent_leverage: number }
      constraints: {
        order_fraction: { minimum_exclusive: number; maximum: number }
        max_total_exposure_fraction: { minimum_exclusive: number; maximum: number }
        max_equivalent_leverage: { minimum_exclusive: number; maximum: number }
      }
    } | null
  }
  capabilities: { period_days: number[]; multi_venue_execution: boolean }
}
export type DeploymentReadiness = { adapter_supported: boolean; credentials_ready: boolean; missing_credentials: string[] }
export type DashboardIdentity = {
  environment?: "local" | "production" | "unknown"
  version?: string
  marketplace_origin?: string
  /** Where the Host runs: "remote" is the user's VPS, opened through an SSH tunnel. */
  placement?: "local" | "remote"
  /** The VPS's short host name, given only with placement "remote". */
  placement_host?: string
  /** Given as false when no service manager runs AlgoRover: it does not start after a reboot or a logout. */
  autostart?: boolean
}

/** A backtest of a saved workspace configuration. */
export type BacktestRequest = {
  strategy: string
  configuration: string
  configuration_revision: number
  base_config_sha256: string
  period_days: number
  /** The exchange whose data and fees the backtest uses, when it is not the configuration's own. */
  venue?: string
}

/** Why an exchange is closed, or not yet known, for one purpose (``strategy.venue.availability``). */
export type VenueReason = { code: string; parameters: Record<string, unknown> }
/** ``ok`` is false when closed, null when not known yet, true when open. */
export type VenuePurpose = { ok: boolean | null; reasons: VenueReason[] }
export type VenueAvailabilityItem = {
  venue: string
  source: "declared" | "derived"
  /** "broker" for a cash-equity venue such as Alpaca; "crypto" for a perpetual venue. */
  asset_class?: "crypto" | "broker" | null
  backtest: VenuePurpose
  run_demo: VenuePurpose
  run_live: VenuePurpose
}
export type VenueListing = { venue: string; mode: "demo" | "live"; status: "fresh" | "pending" | "failed"; fetched_at: string | null; error_code: string | null }
export type VenueAvailability = { strategy: string; version: string; preset: string; venues: VenueAvailabilityItem[]; listings: VenueListing[] }
/** A deployment of a saved workspace configuration to one trading account. */
export type DeployRequest = Omit<BacktestRequest, "period_days"> & { mode: "demo" | "live"; venue: string }
export type StartBacktest = (request: BacktestRequest) => Promise<boolean>
export type Deploy = (request: DeployRequest) => Promise<boolean>
