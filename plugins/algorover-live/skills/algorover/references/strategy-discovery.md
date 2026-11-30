# Strategy discovery and analysis

## Find or recommend

Route every ordinary chat request for finding or recommending strategies through
`algorover_strategy_search`, including identity/keyword lookup, explicit hard filters,
subjective fit, mixed preferences, “recommend a low-risk strategy” and “find something for
small capital”. Preserve the user's locale and every supported hard constraint; keep
unsupported wishes in the natural-language query and disclose constraints the owner cannot
apply. A crypto exchange (Bybit, Bitget, Gate, Hyperliquid and the like) is not a search
constraint: the catalog only knows the exchanges a strategy ships settings for, while after
install the user picks any exchange that lists the strategy's market on its settings page.
Leave such an exchange out of `query` and `filters.venue` (a venue filter naming one is not
applied and is reported in `relaxed_filters`), say that the exchange is chosen after install,
and never conclude from a search that no strategy runs on that exchange. Never call `algorover_strategy_recommend` or discover/execute
`catalog.strategy.recommend` for an ordinary chat request, and never create a V3
questionnaire payload. Only an explicit request to open/start the questionnaire or strategy
onboarding may enter the onboarding flow ([First-use onboarding](first-use.md)). The onboarding App, or its explicitly
requested textual fallback, submits the complete confirmed V2 questionnaire. Preserve the
owner order and never merge repeated searches into a new owner ranking. If the user asks for an exact number of recommendations, send that number as
`limit` (for example, `limit=1`, `limit=2` or `limit=3`); do not let the search tool default
to ten results for a counted request. Use a larger explicit limit only when the user asks for
options or multiple candidates.

## A full Strategy ID

When the user names a strategy by its full Strategy ID (a slug such as
`dual-moving-average-trend-following-strategy`, for example a pasted `Strategy ID: <slug>` from
the Dashboard's “ask AI” prompt), call `algorover_strategy_search` with `strategy_id` set to that
ID exactly as given, plus `locale` and nothing else. Do not shorten or translate the ID, and do
not search by the strategy's name instead. The result is either that exact strategy
(`exact_match.found: true`: use its slug and version for every later step and check that each
later result still names the same slug) or `exact_match.found: false`. When it is not found,
stop: say that no strategy has that exact ID, do not inspect, analyze, install, configure or
run any other strategy in its place, and present `exact_match.candidates` only as similar
strategies the user may choose from. A strategy with a similar name or slug is never the one
the user named.

## Analyze, explain or research a strategy

When the user asks to analyze, explain or research a strategy (its rules, existing validation,
risks, next research steps: what the Dashboard's “ask AI” prompt asks), answer from the catalog.
After the search, execute `catalog.strategy.inspect` with that exact `slug` and `version` and use
its description, published metrics, evidence and warnings. It works whether or not the strategy
is installed. Do not open the Dashboard and do not show a `configuration` card for such a
request. Catalog text says “configured” where a value is tunable: the numbers live in the
strategy package, not in the catalog. For an installed strategy `strategy.configuration.resolve`
returns them; for one that is not installed, say that the exact values are visible after
installing, and do not install it only to answer.

## Rankings and what comes next

Use the `leaderboard` card for rankings by return, drawdown or Sharpe ratio and the `installed`
card for “which strategies do I have” ([In-chat cards](chat-cards.md)). When the user picks a
recommendation from the onboarding card, keep its rank and version.

For strategy work, prefer the Runtime workflow hints. The normal dependency order is
catalog search/recommend, exact inspect, install, configuration resolve, backtest start,
durable job status and result get. Keep the selected slug/version and all returned digests
unchanged. Login is Dashboard-only: ask the user to open the Live Dashboard. Never start
Device Authorization or put credentials, access tokens or refresh tokens in chat.

Next steps: [Strategy library](strategy-library.md) to install,
[Strategy settings](strategy-configuration.md), [Backtests](backtests.md).
