"""Known failure signatures used by the read-only failure diagnostics owner.

Each rule turns owner codes or text evidence into a cause, safe actions and a
verification step. ``codes`` are exact owner failure codes and count as
owner-classified evidence; ``patterns`` are case-insensitive regular
expressions over redacted log, process-output and Nautilus lines and only make
a cause likely. Rules never authorize retries, order changes or repairs.

Add a rule whenever a real incident ends as ``unclassified``; keep the most
specific rules first because they are reported in this order.
"""

from __future__ import annotations

import re
from typing import TypedDict


class DiagnosticRule(TypedDict):
    id: str
    category: str
    title: str
    codes: tuple[str, ...]
    patterns: tuple[str, ...]
    cause: str
    actions: tuple[str, ...]
    verify: str


RULES: tuple[DiagnosticRule, ...] = (
    {
        "id": "exchange_passphrase_invalid",
        "category": "exchange_credentials",
        "title": "Exchange API passphrase rejected",
        "codes": (),
        "patterns": (r"passphrase (?:is )?(?:incorrect|invalid|error)", r"\b50105\b"),
        "cause": "The exchange rejected the API passphrase stored for this account and environment.",
        "actions": (
            "Re-enter the passphrase in the Dashboard credentials page for the same exchange and demo/live environment.",
            "Confirm the key was created for the same environment (demo keys do not work on live and vice versa).",
        ),
        "verify": "Start a new demo run; the startup phase passes exchange authentication.",
    },
    {
        "id": "exchange_authentication_failed",
        "category": "exchange_credentials",
        "title": "Exchange API key authentication failed",
        "codes": ("credentials_missing", "starting_capital_authentication_failed"),
        "patterns": (
            r"invalid api[- _]?key", r"api[- _]?key (?:does not exist|not found|invalid|expired)",
            r"invalid signature", r"signature (?:for this request )?is not valid", r"\bunauthori[sz]ed\b",
            r"\b401\b.*(?:auth|key|sign)", r"permission denied for (?:this )?api", r"ip (?:address )?(?:not )?(?:in )?white ?list",
        ),
        "cause": "The exchange rejected the API key, secret, signature, IP allow-list or key permissions.",
        "actions": (
            "Check the key, secret and passphrase in the Dashboard for the selected exchange environment.",
            "Check the key permissions (read + trade) and the exchange IP allow-list for this machine's egress IP or proxy.",
        ),
        "verify": "The trading account engine reaches ready without an authentication error.",
    },
    {
        "id": "clock_skew",
        "category": "environment",
        "title": "Request timestamp rejected by the exchange",
        "codes": ("timestamp_rejected",),
        "patterns": (r"timestamp (?:for this request )?(?:is )?(?:outside|expired|invalid|ahead)", r"recv_?window", r"request (?:has )?expired", r"clock (?:skew|drift)"),
        "cause": "Signed requests were rejected as expired: the local system clock differs from the exchange clock, or the request spent longer than the receive window in transit (slow network, VPN or proxy). The credential check reports clock_skew only with evidence (timestamp ahead of the exchange, or a request younger than the window still refused); otherwise timestamp_rejected.",
        "actions": ("Enable automatic time synchronization in the operating system.", "If the clock is right, check the network, VPN or proxy latency, then retry."),
        "verify": "The exchange accepts signed requests (account synchronization succeeds).",
    },
    {
        "id": "proxy_or_network_unreachable",
        "category": "network",
        "title": "Exchange or Marketplace endpoint unreachable",
        "codes": ("connection_failed", "market_data_network_unreachable"),
        "patterns": (
            r"error sending request for url", r"connection (?:refused|reset|aborted)", r"connect(?:ion)? ?timed? ?out", r"timed out", r"name or service not known",
            r"nodename nor servname", r"getaddrinfo", r"temporary failure in name resolution", r"network is unreachable",
            r"no route to host", r"proxy(?:error| connection| authentication)", r"tunnel connection failed", r"\b(?:502|503|504)\b",
            r"websocket (?:connection )?(?:closed|failed|error)", r"connection_failed:",
        ),
        "cause": "A network connection to the exchange or service failed (DNS, proxy, firewall, VPN or exchange outage).",
        "actions": (
            "Check the network and VPN settings: this machine must reach the exchange, directly or through a VPN; "
            "if the VPN is a local proxy, check the AlgoRover proxy setting.",
            "Check the exchange status page for an outage in the selected region.",
            "The reason detail names the client (market data or execution), the step it waited on and the endpoint; "
            "a new instance stops after three failed attempts, so retry it from its actions once the exchange is reachable.",
        ),
        "verify": "A new run passes the startup connection phase.",
    },
    {
        "id": "market_data_region_restricted",
        "category": "network",
        "title": "Exchange refused this network location",
        "codes": ("market_data_access_restricted",),
        "patterns": (r"restricted location", r"\bHTTP\s+451\b"),
        "cause": "The exchange refused market data for this machine's egress IP region (Binance answers HTTP 451).",
        "actions": (
            "Check the network and VPN settings: connect through a VPN node outside the exchange's restricted regions "
            "(for Binance, not the United States), then start a new backtest.",
        ),
        "verify": "A new backtest passes its data preparation phase.",
    },
    {
        "id": "market_data_credentials_rejected",
        "category": "exchange_credentials",
        "title": "Exchange refused the API credentials used to download backtest data",
        "codes": ("market_data_authentication_failed",),
        "patterns": (),
        "cause": "The exchange answered HTTP 401 to the market-data download: the saved API key or secret for this "
                 "exchange is missing, invalid or expired, or belongs to the other environment (a live key saved as "
                 "demo, or a demo key saved as live). The failure names the exchange and, when known, the environment "
                 "(mode). The requested period and markets are not the cause.",
        "actions": (
            "Run credentials.test for the exchange and mode named in the failure and follow its result.",
            "Re-enter the API key and secret in the Dashboard credentials page for that exchange and environment "
            "(Alpaca backtests use the paper trading key), then start a new backtest.",
        ),
        "verify": "A new backtest passes its data preparation phase.",
    },
    {
        "id": "subscription_failed",
        "category": "market_data",
        "title": "Market data subscription failed",
        "codes": (),
        "patterns": (r"subscription_failed:", r"subscri(?:be|ption) (?:failed|error|rejected)"),
        "cause": "The exchange refused or dropped a market-data subscription (unknown symbol, channel limit or connection loss).",
        "actions": ("Check that the configured market exists on the selected exchange environment and is tradable.",),
        "verify": "A new run receives market data after startup.",
    },
    {
        "id": "tls_certificate",
        "category": "network",
        "title": "TLS certificate verification failed",
        "codes": (),
        "patterns": (r"certificate verify failed", r"ssl(?:error|: )", r"self[- ]signed certificate", r"unable to get local issuer"),
        "cause": "HTTPS verification failed, usually because a proxy, antivirus or corporate network intercepts TLS.",
        "actions": ("Use a proxy that does not intercept TLS, or disable HTTPS inspection for exchange domains.",),
        "verify": "The same request succeeds without a certificate error.",
    },
    {
        "id": "rate_limited",
        "category": "exchange_limits",
        "title": "Rate limited by the exchange or service",
        "codes": ("rate_limited",),
        "patterns": (r"\b429\b", r"too many requests", r"rate ?limit", r"request (?:frequency|limit) exceeded"),
        "cause": "Requests exceeded the exchange or Marketplace rate limit.",
        "actions": ("Wait before retrying and avoid running several strategies or tools on the same key at once.",),
        "verify": "The next attempt after the wait does not return 429/rate-limit errors.",
    },
    {
        "id": "insufficient_balance",
        "category": "exchange_order_rejected",
        "title": "Insufficient balance or margin",
        "codes": (),
        "patterns": (r"insufficient (?:balance|margin|funds|available)", r"not enough (?:balance|margin|funds)", r"margin (?:is )?insufficient", r"account has insufficient"),
        "cause": "The exchange rejected an order because the account lacks free balance or margin for the configured size.",
        "actions": ("Fund the account or reduce the configured order size/leverage, then start a new run.",),
        "verify": "New orders are accepted (no insufficient-balance rejections in the run log).",
    },
    {
        "id": "order_size_rules",
        "category": "exchange_order_rejected",
        "title": "Order violates exchange size/price rules",
        "codes": (),
        "patterns": (
            r"min(?:imum)?[ _]?notional", r"lot[ _]?size", r"tick[ _]?size", r"(?:order )?(?:size|quantity|amount) (?:is )?too (?:small|large)",
            r"below (?:the )?minimum", r"precision (?:error|invalid|exceed)", r"invalid (?:quantity|price|size)",
        ),
        "cause": "An order quantity or price did not meet the market's minimum notional, lot size, tick size or precision.",
        "actions": ("Increase the order size above the market minimum or pick a market whose minimum fits the capital.",),
        "verify": "New orders for this market are accepted.",
    },
    {
        "id": "order_rejected_generic",
        "category": "exchange_order_rejected",
        "title": "Exchange rejected an order",
        "codes": (),
        "patterns": (r"order ?rejected", r"OrderRejected", r"OrderDenied", r"reject(?:ed)? reason"),
        "cause": "The exchange or the risk engine rejected at least one order; the rejection reason is in the evidence lines.",
        "actions": ("Read the rejection reason in the evidence and correct the configuration it points to.",),
        "verify": "New orders are accepted without the same rejection reason.",
    },
    {
        "id": "market_exposure_conflict",
        "category": "account_state",
        "title": "Orders or positions on the instance's markets belong to no instance or to another one",
        "codes": ("exposure_unattributed", "exposure_owned_by_other"),
        "patterns": (),
        "cause": "Startup failed because the exchange account has orders or a position on a market this instance trades that the platform cannot attribute to it. The strategy does not run. Resuming an instance that already owns its position is a separate path and is not this failure.",
        "actions": (
            "Adopt the exposure into the instance (only strategies that declare it) or flatten the market from the instance's actions.",
            "The instance starts once the market is flat or owned by it. Do not resume a different instance to take over a position it never owned.",
        ),
        "verify": "The instance leaves failed and runs, and the pre-existing position is not listed as a new fill.",
    },
    {
        "id": "account_sync_failed",
        "category": "account_state",
        "title": "Trading account checks did not complete at startup",
        "codes": ("reconciliation_failed", "account_unavailable", "startup_incomplete",
                  "starting_capital_read_failed"),
        "patterns": (r"reconciliation (?:failed|timed out)", r"failed to (?:reconcile|load) (?:account|portfolio|positions|orders)"),
        "cause": "The engine could not confirm that the trading account was ready before activating the strategy.",
        "actions": ("Check the startup reason on the trading page, the latest credential test and the run log.",),
        "verify": "The trading account engine reaches ready.",
    },
    {
        "id": "account_not_tradable",
        "category": "account_state",
        "title": "The configured account cannot trade",
        "codes": ("account_empty", "account_address_is_agent", "account_key_mismatch", "account_type_unsupported"),
        "patterns": (),
        "cause": "The account read holds no funds, or the configured address and key do not name one account the key can trade (on Hyperliquid, an agent wallet's address, a key without authority over the address, or a sub-account or vault).",
        "actions": ("Run credentials.test for this venue and mode and follow its result. On Hyperliquid enter the main account address and keep the agent's private key; fund the account on the selected network. Then retry the instance.",),
        "verify": "credentials.test shows no warning and the trading account engine reaches ready.",
    },
    {
        "id": "instrument_unavailable",
        "category": "configuration",
        "title": "Configured market not available",
        "codes": ("market_resolution",),
        "patterns": (r"instrument (?:not found|unavailable)", r"no instrument", r"unknown (?:symbol|instrument)", r"symbol (?:not found|does not exist|is not supported)"),
        "cause": "The configured market does not exist, is delisted or is not offered in the selected exchange environment.",
        "actions": ("Choose a market the exchange environment supports in the strategy workspace, then start again.",),
        "verify": "The run loads the instrument at startup.",
    },
    {
        "id": "order_state_unknown",
        "category": "trading_outcome_unknown",
        "title": "Order outcome could not be confirmed",
        "codes": ("order_unresolved", "trading_command_outcome_unknown"),
        "patterns": (r"unknown_fill",),
        "cause": "An order or stop was sent but its final state could not be confirmed; it may or may not have taken effect.",
        "actions": (
            "Check open orders, fills and positions directly on the exchange before doing anything else.",
            "Do not repeat the original request with a new idempotency key; the engine keeps querying the exchange and resolves unresolved orders itself.",
        ),
        "verify": "Exchange order history shows the final state of the affected orders.",
    },
    {
        "id": "exposure_limit",
        "category": "risk_guard",
        "title": "Risk guard stopped trading",
        "codes": ("exposure_limit",),
        "patterns": (r"exposure_limit_exceeded", r"opening_blocked"),
        "cause": "The risk gate denied an order that would exceed the configured exposure limit; the instance keeps running.",
        "actions": ("Review the strategy exposure limit and current positions.",),
        "verify": "New opening orders are accepted inside the configured limit.",
    },
    {
        "id": "market_data_invalid",
        "category": "market_data",
        "title": "Invalid market data received",
        "codes": ("market_data_stale", "snapshot_unavailable"),
        "patterns": (r"data_invalid",),
        "cause": "Market data or the account snapshot was not current, so the instance is reduce-only until it recovers.",
        "actions": ("Check exchange data availability for the market; the restriction clears by itself when data is current.",),
        "verify": "The instance risk reasons are empty again.",
    },
    {
        "id": "strategy_state_unavailable",
        "category": "risk_guard",
        "title": "Strategy state cannot be saved reliably",
        "codes": ("strategy_state_unavailable",),
        "patterns": (r"strategy state capture failed",),
        "cause": "Strategy state capture failed or its saved state exceeded the size limit; new opening orders are restricted.",
        "actions": ("Inspect the strategy state capture error and saved-state size in its running log.",),
        "verify": "Successful capture of a valid state clears this risk reason, including when its contents are unchanged.",
    },
    {
        "id": "process_exited",
        "category": "process",
        "title": "Trading node or engine ended unexpectedly",
        "codes": ("node_stopped_unexpectedly", "engine_crash_loop", "engine_unresponsive", "worker_restarted"),
        "patterns": (r"killed", r"segmentation fault", r"out of memory", r"memoryerror", r"sigkill", r"exit(?:ed)? with (?:code|status) -?\d+"),
        "cause": "The trading node or account engine ended without a normal stop (strategy callback exception, crash, kill or memory). Every trading account that trades holds its own node process and nothing limits how many run at once: when the computer runs out of memory the system ends one of them without a traceback.",
        "actions": (
            "Look at the last engine output and Nautilus log lines for the exception.",
            "No exception and trading.service.status reports memory.low: the computer is short of memory. Stop strategies that are not needed or use a machine with more memory.",
            "Instances resume automatically with backoff; after repeated failures use retry or restart_engine from the actions.",
        ),
        "verify": "The instance stays running.",
    },
    {
        "id": "run_already_active",
        "category": "conflict",
        "title": "Another instance holds this trading account",
        "codes": ("instance_limit_reached", "job_conflict"),
        "patterns": (),
        "cause": "One instance may run per trading account in this version (other trading accounts are not affected: they run side by side). A failed instance keeps its slot until it is stopped; parameters.holders names each holder and its state.",
        "actions": ("Stop the instance holding the slot on this trading account, failed ones included (keep or flatten), before starting another.",),
        "verify": "The account's snapshot shows no other instance holding the slot.",
    },
    {
        "id": "configuration_invalid",
        "category": "configuration",
        "title": "Strategy configuration invalid or changed",
        "codes": (
            "configuration_invalid", "preset_invalid", "preset_not_found",
            "workspace_identity_changed", "strategy_identity_changed", "prepared_intent_expired",
            "strategy_package_changed", "strategy_contract_unsupported", "resume_unsupported",
            "backtest_preset_unknown", "backtest_period_invalid", "invalid_product_input",
        ),
        "patterns": (r"validationerror", r"invalid configuration", r"missing required (?:field|parameter)"),
        "cause": "The strategy configuration, preset or prepared intent was invalid or changed after it was prepared.",
        "actions": ("Review and save the strategy workspace again, then prepare/start a new run.",),
        "verify": "Configuration resolve succeeds and the new run starts.",
    },
    {
        "id": "strategy_error",
        "category": "strategy_code",
        "title": "Strategy code failed",
        "codes": ("strategy_error", "strategy_load_failed", "strategy_state_invalid"),
        "patterns": (r"on_start", r"on_load", r"traceback"),
        "cause": "The strategy failed to import, to restore its saved state, or raised in on_start.",
        "actions": ("Read the exception in the evidence; install a fixed strategy version or retry if the cause was external.",),
        "verify": "The instance reaches running after retry.",
    },
    {
        "id": "venue_account_changed",
        "category": "exchange_credentials",
        "title": "Credentials now belong to another exchange account",
        "codes": ("venue_account_mismatch",),
        "patterns": (),
        "cause": "The API key belongs to a different exchange account than the one this trading account journal tracks.",
        "actions": ("Restore the original credentials, or archive the journal and rebind (positions on the old account are then no longer tracked).",),
        "verify": "The trading account engine reaches ready.",
    },
    {
        "id": "backtest_data",
        "category": "backtest_data",
        "title": "Backtest data unavailable or incomplete",
        "codes": ("backtest_data_preparation_failed", "data_request_invalid", "catalog_coverage_insufficient"),
        "patterns": (r"no (?:bars|data|trades) (?:found|available)", r"coverage", r"data (?:is )?(?:missing|incomplete|unavailable)"),
        "cause": "Historical data for the requested markets and period could not be prepared or is incomplete. "
                 "backtest_data_preparation_failed is the general code: the failure parameters (error_type, http_status, "
                 "endpoint) and the job output in the evidence say what the exchange answered.",
        "actions": (
            "Read error_type and http_status in the failure and the job output first: an HTTP 403 or 429 is a refusal "
            "by the exchange (permissions, data entitlement, rate limit), not missing history.",
            "If the evidence shows missing or incomplete history, shorten the period or choose markets with available "
            "history, then start a new backtest.",
        ),
        "verify": "The new backtest completes its data preparation phase.",
    },
    {
        "id": "market_data_not_available",
        "category": "backtest_data",
        "title": "The backtest exchange does not have the requested market data",
        "codes": ("market_data_insufficient", "market_instrument_not_listed"),
        "patterns": (),
        "cause": "The exchange chosen for the backtest does not list the market, or its history starts after the backtest period begins; "
                 "the failure names the exchange, the market and, when there is some history, the first date it has. "
                 "Hyperliquid only returns about the latest 5000 candles of the requested interval; a longer request fails here and says how many bars are available, instead of backtesting the shorter series.",
        "actions": (
            "Choose another exchange for the backtest (a strategy can run on an exchange other than the one it was backtested on), "
            "or shorten the period to start after the first available date.",
        ),
        "verify": "The new backtest completes its data preparation phase.",
    },
    {
        "id": "instrument_not_listed",
        "category": "deployment",
        "title": "The exchange does not list the strategy's market",
        "codes": ("instrument_not_listed",),
        "patterns": (),
        "cause": "The exchange's current market list for this mode (demo or live) does not contain a market the configuration trades; "
                 "demo markets are often fewer than live ones.",
        "actions": (
            "Choose an exchange (or the live mode) that lists the market, or change the strategy's market in its configuration.",
        ),
        "verify": "Deploying again passes the market check.",
    },
    {
        "id": "venue_listing_unavailable",
        "category": "network",
        "title": "The exchange's market list could not be read",
        "codes": ("venue_listing_unavailable",),
        "patterns": (),
        "cause": "Before deploying, AlgoRover checks that the exchange lists the market; that request failed "
                 "(network, proxy, a restricted region or the exchange being down). The reason names the failure.",
        "actions": (
            "Check the network and VPN settings, as for any exchange connection, then deploy again; the check is retried each time.",
        ),
        "verify": "Deploying again passes the market check.",
    },
    {
        "id": "backtest_execution",
        "category": "backtest",
        "title": "Backtest engine failed",
        "codes": ("backtest_execution_failed", "backtest_report_failed"),
        "patterns": (),
        "cause": "The backtest engine or report generation failed after data was prepared; the strategy code or its parameters may raise an error.",
        "actions": ("Check the evidence lines for the strategy exception; try the default preset to isolate parameter problems.",),
        "verify": "A backtest with the same inputs completes.",
    },
    {
        "id": "authentication_required",
        "category": "marketplace_auth",
        "title": "AlgoRover sign-in required or expired",
        "codes": ("auth_required", "invalid_token", "account_required", "insufficient_scope"),
        "patterns": (r"refresh token (?:expired|invalid|revoked)", r"not authenticated"),
        "cause": "The AlgoRover session is missing, expired or lacks permission for this action.",
        "actions": ("Sign in again from the Live Dashboard.",),
        "verify": "identity.status.get reports an authenticated account.",
    },
    {
        "id": "marketplace_unavailable",
        "category": "marketplace",
        "title": "Marketplace service unavailable",
        "codes": ("service_unavailable", "auth_service_unavailable", "download_quota_unavailable", "owner_temporarily_unavailable"),
        "patterns": (),
        "cause": "The AlgoRover Marketplace or a local owner was temporarily unavailable.",
        "actions": ("Retry later; if it persists, check network/proxy settings.",),
        "verify": "The same read operation succeeds.",
    },
    {
        "id": "download_quota",
        "category": "marketplace",
        "title": "Strategy download quota exceeded",
        "codes": ("download_quota_exceeded", "version_unavailable"),
        "patterns": (),
        "cause": "The account's download quota is used up or the requested version is no longer published.",
        "actions": ("Wait for the quota window or choose a published version.",),
        "verify": "strategy.install completes.",
    },
    {
        "id": "strategy_install_unsafe",
        "category": "install",
        "title": "Strategy package rejected during install",
        "codes": ("strategy_install_unsafe", "strategy_not_installed"),
        "patterns": (r"digest mismatch", r"checksum mismatch", r"bad zip"),
        "cause": "The downloaded strategy package failed verification or is not installed.",
        "actions": ("Reinstall the exact strategy version from the Dashboard.",),
        "verify": "strategy.installed.list shows the exact version.",
    },
    {
        "id": "disk_or_permission",
        "category": "environment",
        "title": "Disk full or file permission problem",
        "codes": ("job_store_corrupt", "journal_unavailable"),
        "patterns": (r"no space left", r"disk (?:is )?full", r"permission denied", r"read-only file system", r"errno 13", r"errno 28"),
        "cause": "Local state could not be written or read (disk full, permissions, or a damaged state file).",
        "actions": ("Free disk space and check that the AlgoRover state folder belongs to the current user.",),
        "verify": "A new job writes its record and completes.",
    },
    {
        "id": "python_module_missing",
        "category": "runtime",
        "title": "Runtime Python component missing",
        "codes": ("capability_unavailable",),
        "patterns": (r"modulenotfounderror", r"importerror", r"no module named", r"dll load failed", r"symbol not found"),
        "cause": "The installed Runtime is missing or cannot load a required Python/native component.",
        "actions": ("Run the plugin's Runtime repair (algorover_runtime_repair) and try again.",),
        "verify": "runtime.status.get lists the required capability as available.",
    },
    {
        "id": "internal_error",
        "category": "internal",
        "title": "Unhandled internal error",
        "codes": ("owner_internal_failure", "owner_output_contract_violation", "invalid_worker_response", "INTERNAL_ERROR"),
        "patterns": (),
        "cause": "An unexpected exception inside AlgoRover; the exception type/message in the evidence identifies the component.",
        "actions": ("Report the diagnostic bundle (reference IDs and evidence lines) to AlgoRover support.",),
        "verify": "Not user-verifiable; needs a product fix.",
    },
)

COMPILED_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    rule["id"]: tuple(re.compile(pattern, re.IGNORECASE) for pattern in rule["patterns"])
    for rule in RULES
}

EFFECT_GUIDANCE: dict[str, str] = {
    "known_no_effect": "The failed request had no external effect; it is safe to correct the cause and start again.",
    "applied": "The request took effect before failing; read the current state instead of repeating it.",
    "unknown": "It is unknown whether the request reached the exchange. Check orders, fills and positions on the exchange before any new action; never repeat the request automatically.",
    "not_applicable": "No external side effect is involved.",
}
