"""Venue catalog and per-venue preset variants derived from a strategy's own preset.

A strategy preset names the venue it was benchmarked on and its markets there. This module
knows how every registered venue names the same linear perpetual, and from that builds the
``venue_variants`` entry a preset would otherwise declare by hand, so the venue a user picks
no longer has to appear in the strategy (docs/architecture/adr/0024-venue-decoupling.md).

Pure standard library: no NautilusTrader, no files, no environment, so the Host can import it.
Explicit declarations always win; a preset shape that cannot be expressed reversibly is left
untouched (``derive_variant`` answers ``None``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import replace
import re
from typing import Any

# Same suffixes ``algorover_backtest_core.preset_schema.VARIANT_STRATEGY_SUFFIXES`` lets a
# variant override in the ``strategy`` section (the submodule is not imported on purpose).
# A strategy field that holds instrument ids must end with one of these. The prefix is the
# strategy's own name (``auction_long_instrument_ids``); anything else stays as trading logic.
STRATEGY_OVERRIDE_SUFFIXES = ("instrument_id", "instrument_ids", "bar_type", "bar_types")
QUOTE_CURRENCIES = ("USDT", "USDC")
PURPOSES = ("backtest", "run")
# The regular US cash session. A venue sets this in ``trading_hours`` only when it
# declares that its stock market is limited to those hours.
US_EQUITY_SESSION = "us_equity"
# Settings that describe the account, not the exchange, and therefore follow the preset.
_ACCOUNT_KEYS_KEPT = (
    "starting_balance", "default_leverage", "leverages", "liquidation_enabled", "liquidation_trigger_ratio",
    "liquidation_cancel_open_orders", "oms_type", "base_currency", "allow_cash_borrowing",
)


@dataclass(frozen=True)
class VenueProfile:
    venue: str
    instrument_template: str            # "{base}" and "{quote}" placeholders, linear perpetual
    instrument_pattern: re.Pattern[str]  # reverses the template: groups ``base`` and ``quote``
    account_type: str
    maker_fee_bps: float
    taker_fee_bps: float
    backtest_data: bool                 # a dedicated, verified historical bar downloader exists
    instrument_types: tuple[str, ...] = ()
    settle_currency: str | None = None  # the venue settles in one currency whatever the quote of the benchmark pair
    asset_class: str = "crypto"        # "crypto" or "broker"; a broker names equities, not perpetuals
    # Crypto venues that list stock perpetuals under the same template as linear perpetuals.
    # Hyperliquid stays off: its stock contracts are HIP-3 and are out of scope.
    maps_listed_equities: bool = False
    # The venue's own spelling of an asset when it differs from the one strategies use (Kraken: BTC is XBT).
    base_aliases: tuple[tuple[str, str], ...] = ()
    # Adapter option naming the product the adapter must load (Kraken defaults to spot, the catalog is futures).
    product_types: tuple[str, ...] = ()
    # None: this venue has not declared a trading-hour limit. Its stock tokens and stock
    # contracts trade 24 hours, and no session check runs. A value is the session the venue
    # itself limits stock trading to; only then is a strategy's session compared with it.
    trading_hours: str | None = None

    # When the instrument has no quote currency, this is used only for mapping the strategy's
    # trading pair; the actual settlement currency is owned by settle_currency.
    default_quote: str | None = None
    # Registered when the contract symbol contains the quote currency and the exchange lists only
    # some of them (Aster maps only USDT); empty means no restriction.
    allowed_quotes: tuple[str, ...] = ()
    # The instrument symbol or logical reference currency may be an alias; used only for strict
    # currency validation and does not change the existing pair derivation.
    native_quote: str | None = None
    # Other names people type for the venue ("Gate"), compared without punctuation.
    aliases: tuple[str, ...] = ()
    # What a backtest on this venue assumes and the user is told before running one (keys the pages
    # translate): e.g. ``fixed_backtest_fee``, ``funding_excluded``.
    backtest_assumptions: tuple[str, ...] = ()
    # The history downloader picks its API by account type, so a download of a perpetual names it.
    history_names_account_type: bool = False
    # The Runtime capability a run or backtest on this venue needs; a platform may ship without it.
    requires_capability: str | None = None

    @property
    def fixed_backtest_fees(self) -> bool:
        """A backtest here always runs on this catalog's fees: a preset without fees is given them, and
        the fees saved for another run venue are not carried over."""
        return "fixed_backtest_fee" in self.backtest_assumptions

    @property
    def perpetual_suffix(self) -> str:
        """What follows the pair in a perpetual's id (``-PERP.BINANCE``)."""
        return self.instrument_template.rsplit("}", 1)[-1]

    def currencies(self, identifier: str) -> tuple[str, str] | None:
        """Return the native (quote currency, settlement currency), e.g. (USD, USDC) for dYdX."""
        pair = self.split(identifier)
        if pair is None:
            return None
        quote = self.native_quote or pair[1]
        return quote, self.settle_currency or quote

    def instrument_id(self, base: str, quote: str) -> str:
        if self.asset_class == "broker":
            return self.instrument_template.format(ticker=base, mic=quote)
        if self.allowed_quotes and quote not in self.allowed_quotes:
            raise ValueError(f"{self.venue} does not support quote {quote}")
        base = dict(self.base_aliases).get(base, base)
        return self.instrument_template.format(base=base, quote=quote)

    def split(self, instrument_id: str) -> tuple[str, str] | None:
        match = self.instrument_pattern.fullmatch(instrument_id)
        if match is None:
            return None
        if self.asset_class == "broker":
            return match["ticker"], match["mic"]
        base = {venue_name: name for name, venue_name in self.base_aliases}.get(match["base"], match["base"])
        return base, match.groupdict().get("quote") or self.default_quote


_QUOTES = "|".join(QUOTE_CURRENCIES)
CATALOG: Mapping[str, VenueProfile] = {
    profile.venue: profile for profile in (
        VenueProfile("BINANCE", "{base}{quote}-PERP.BINANCE",
                     re.compile(rf"(?P<base>[A-Z0-9]+?)(?P<quote>{_QUOTES})-PERP\.BINANCE"),
                     "USDT_FUTURES", 2.0, 5.0, True, maps_listed_equities=True, history_names_account_type=True),
        VenueProfile("OKX", "{base}-{quote}-SWAP.OKX",
                     re.compile(rf"(?P<base>[A-Z0-9]+)-(?P<quote>{_QUOTES})-SWAP\.OKX"),
                     "MARGIN", 1.2, 3.0, True, ("SWAP",), maps_listed_equities=True),
        # VIP0 USDT-M perpetuals: maker 0.02%, taker 0.05%. Not the market-maker rebate.
        VenueProfile("GATEIO", "{base}_{quote}-PERP.GATEIO",
                     re.compile(rf"(?P<base>[A-Z0-9]+)_(?P<quote>{_QUOTES})-PERP\.GATEIO"),
                     "MARGIN", 2.0, 5.0, True, maps_listed_equities=True, aliases=("GATE",)),
        # Names are the ones the adapters load (scripts/dev/venue_smoke.py ran each on its demo account).
        # Fees are the venues' public base rates. Historical bars have a dedicated downloader
        # (backtest_data).
        VenueProfile("BYBIT", "{base}{quote}-LINEAR.BYBIT",
                     re.compile(r"(?P<base>[A-Z0-9]+?)(?P<quote>USDT)-LINEAR\.BYBIT"),
                     "MARGIN", 2.0, 5.5, True, maps_listed_equities=True),
        VenueProfile("BITGET", "{base}{quote}-{quote}-FUTURES.BITGET",
                     re.compile(r"(?P<base>[A-Z0-9]+?)(?P<quote>USDT)-(?P=quote)-FUTURES\.BITGET"),
                     "MARGIN", 2.0, 6.0, True, maps_listed_equities=True),
        # Hyperliquid perpetuals are quoted and settled in USDC but named ``BTC-USD-PERP``.
        # candleSnapshot only returns about the latest 5000 bars; a longer request fails
        # as market_data_insufficient instead of backtesting the truncated series.
        VenueProfile("HYPERLIQUID", "{base}-USD-PERP.HYPERLIQUID",
                     re.compile(r"(?P<base>[A-Za-z0-9]+)-(?P<quote>USD)-PERP\.HYPERLIQUID"),
                     "MARGIN", 1.5, 4.5, True, settle_currency="USDC", native_quote="USDC"),
        # dYdX labels the quote as USD while the account settles in USDC; the fees are a backtest
        # assumption that can be overridden.
        VenueProfile("DYDX", "{base}-USD-PERP.DYDX",
                     re.compile(r"(?P<base>[A-Z0-9]+)-(?P<quote>USD)-PERP\.DYDX"),
                     "MARGIN", 2.0, 5.0, True, settle_currency="USDC",
                     allowed_quotes=("USD", "USDT", "USDC")),
        # Kraken USD-margined perpetuals (flexible futures) are ``PF_XBTUSD``: quoted and settled in USD,
        # BTC is spelled XBT. Spot and the inverse ``PI_`` contracts are not mapped. Fees are the base
        # tier of the public schedule. The charts endpoint is a dedicated downloader (``_pull_kraken_bars``).
        VenueProfile("KRAKEN", "PF_{base}USD.KRAKEN",
                     re.compile(r"PF_(?P<base>[A-Z0-9]+?)(?P<quote>USD)\.KRAKEN"),
                     "MARGIN", 2.0, 5.0, True, settle_currency="USD",
                     base_aliases=(("BTC", "XBT"),), product_types=("FUTURES",)),
        # Lighter perpetuals are named by the base coin and are actually quoted and settled in
        # USDC; equity perpetuals are not mapped.
        VenueProfile("LIGHTER", "{base}-PERP.LIGHTER",
                     re.compile(r"(?P<base>[A-Z0-9]+)-PERP\.LIGHTER"),
                     "MARGIN", 0.0, 0.0, True, settle_currency="USDC", default_quote="USDT", native_quote="USDC"),
        # Aster USDT perpetuals (``BTCUSDT-PERP.ASTER``); the fees are the general Crypto tier of
        # the public documentation (maker 0, taker 4 bps, checked 2026-11-05), without Group B,
        # RWA or VIP discounts. Contracts quoted in USDC or USD1 are not mapped.
        VenueProfile("ASTER", "{base}{quote}-PERP.ASTER",
                     re.compile(r"(?P<base>[A-Z0-9]+?)(?P<quote>USDT)-PERP\.ASTER"),
                     "MARGIN", 0.0, 4.0, True, settle_currency="USDT", allowed_quotes=("USDT",)),
        # Kalshi perpetuals (``KXBTCPERP``) are quoted and settled in USD. The adapter names them
        # ``BTC-USD-PERP.KALSHI`` on both exchanges (demo tickers carry a series digit) and prices them
        # per coin, with the contract size as multiplier. KSHIB and KPEPE are 1000 SHIB and 1000 PEPE.
        # Fees are tier 0 of the public schedule (maker 0.02%, taker 0.12%). ``_pull_kalshi_bars``
        # downloads the public 1-minute and 1-hour candles; history starts at the 2026-06-04 listing.
        VenueProfile("KALSHI", "{base}-USD-PERP.KALSHI",
                     re.compile(r"(?P<base>[A-Z0-9]+)-(?P<quote>USD)-PERP\.KALSHI"),
                     "MARGIN", 2.0, 12.0, True, settle_currency="USD",
                     base_aliases=(("1000SHIB", "KSHIB"), ("1000PEPE", "KPEPE"))),
        # Only historical backtests are supported in this phase; the fixed fees are a project
        # assumption, not the account's actual fees.
        VenueProfile("COINBASE_INTL", "{base}_USDC-PERPETUAL.COINBASE_INTL",
                     re.compile(r"(?P<base>[A-Z0-9]+)_(?P<quote>USDC)-PERPETUAL\.COINBASE_INTL"),
                     "MARGIN", 1.5, 3.5, True, settle_currency="USDC", aliases=("COINBASE",),
                     backtest_assumptions=("funding_excluded", "existing_margin_model", "fixed_backtest_fee")),
        # Deribit crypto USDC linear perpetuals (``BTC_USDC-PERPETUAL``), keeping the 1000 prefix;
        # inverse perpetuals and equity or commodity perpetuals are not mapped.
        # The fees come from the mainnet public contract metadata (on 2026-11-14 every perpetual
        # was maker 1.5, taker 3.5 bps) and were not compared with the official fee page.
        # ``algorover.venues.deribit.history`` is the dedicated history downloader; non-native
        # intervals are synthesized from 1 or 2 hours.
        VenueProfile("DERIBIT", "{base}_USDC-PERPETUAL.DERIBIT",
                     re.compile(r"(?P<base>[A-Z0-9]+)_(?P<quote>USDC)-PERPETUAL\.DERIBIT"),
                     "MARGIN", 1.5, 3.5, True, settle_currency="USDC"),
        # KRW spot. USDT-quoted markets are not on this API, so a USDT perpetual preset does not derive.
        # Fees are the published base schedule without the optional 30-day coupon: 0.25% both sides.
        # Historical bars are the public v1 minute candles, checked on 2026-11-10 (250 contiguous 1-minute bars, 5 hourly bars).
        # The account is CASH. Spot accounts can run; position reports stay empty.
        VenueProfile("BITHUMB", "{base}-{quote}.BITHUMB",
                     re.compile(r"(?P<base>[A-Z0-9]+)-(?P<quote>KRW)\.BITHUMB"),
                     "CASH", 25.0, 25.0, True, settle_currency="KRW",
                     allowed_quotes=("KRW",)),
        # KRW and USDT spot. A USDT perpetual preset derives onto the USDT spot pair.
        # BTC-quoted markets stay unmapped. Fees are 0.05% both sides on both books.
        # The engine account is multi-currency CASH. The starting balance keeps the benchmark currency.
        # Historical bars are the public minute candles. There is no demo host.
        VenueProfile("UPBIT", "{base}-{quote}.UPBIT",
                     re.compile(r"(?P<base>[A-Z0-9]+)-(?P<quote>USDT|KRW)\.UPBIT"),
                     "CASH", 5.0, 5.0, True,
                     allowed_quotes=("USDT", "KRW")),
        # Equities are ``{ticker}:{listing MIC}.ALPACA``. The listing venue comes from the benchmark
        # preset; it is not generated from a base/quote template. Backtests keep the preset's CASH
        # account. A run uses the account type the Alpaca execution adapter reports (MARGIN), via
        # ``trading.capabilities.run_account_type``. ``_pull_alpaca_bars`` is a dedicated downloader,
        # so historical bars are verified.
        VenueProfile("ALPACA", "{ticker}:{mic}.ALPACA",
                     re.compile(r"(?P<ticker>[A-Z][A-Z0-9]*):(?P<mic>[A-Z]+)\.ALPACA"),
                     "CASH", 0.0, 0.0, True, asset_class="broker",
                     trading_hours=US_EQUITY_SESSION),
        # Equities are ``{ticker}.{US|HK}.LONGBRIDGE``. An Alpaca listing MIC maps onto
        # that market code; a crypto pair still cannot become an equity. US names keep
        # the preset's USD cash account. HK names keep HKD, and a mixed-currency basket
        # is not derived. ``_pull_longbridge_bars`` is a dedicated downloader. A run uses
        # the adapter's MARGIN account via ``trading.capabilities.run_account_type``.
        VenueProfile("LONGBRIDGE", "{ticker}.{mic}.LONGBRIDGE",
                     re.compile(r"(?P<ticker>[A-Z0-9]+)\.(?P<mic>US|HK)\.LONGBRIDGE"),
                     "CASH", 0.0, 0.0, True, asset_class="broker",
                     trading_hours=US_EQUITY_SESSION, requires_capability="longbridge"),
    )
}


def declared_trading_hours(venue: str) -> str | None:
    """The trading-hour limit ``venue`` itself declares, or None when it declares none.

    None means stock tokens and stock contracts on that venue trade 24 hours.
    An unknown venue has not declared a limit either.
    """
    profile = CATALOG.get(str(venue).upper())
    return None if profile is None else profile.trading_hours


@dataclass(frozen=True)
class DerivableMarket:
    """One benchmark instrument and every bar type it subscribes, in preset order.

    A crypto perpetual fills ``base`` and ``quote``. A broker equity fills ``ticker`` and
    ``listing_mic`` (the listing venue, such as ``ARCA``) and leaves the pair empty.
    """

    instrument_id: str
    bar_types: tuple[str, ...]
    base: str | None = None
    quote: str | None = None
    ticker: str | None = None
    listing_mic: str | None = None


def instrument_id(venue: str, base: str, quote: str, kind: str = "perpetual") -> str:
    """The instrument id of ``base``/``quote`` on ``venue`` (PRD 4.2). Only linear perpetuals for now.

    A broker has no base/quote template: its equity ids keep the listing venue from the benchmark preset.
    """
    if kind != "perpetual":
        raise ValueError(f"unsupported instrument kind {kind!r}")
    profile = _profile(venue)
    if profile.asset_class == "broker":
        raise ValueError(
            f"venue {profile.venue} names each equity from the benchmark preset's listing venue, "
            "not from a base/quote template",
        )
    return profile.instrument_id(str(base).upper(), str(quote).upper())


def translate_instrument_id(instrument_id: str, target_venue: str) -> str:
    """The same linear perpetual as ``instrument_id``, spelled for ``target_venue``.

    Use this when code holds one id and a target venue outside preset resolution: a porting
    script, a test, or a strategy computing a related id. Preset fields are rewritten by
    ``derive_variant`` before the strategy is constructed, so a resolved config must not be
    translated again. The source venue is the suffix after the last dot. Equity ids are refused.
    Raises ``ValueError`` when the id does not reverse through its own venue, or the target
    venue's own pattern cannot name that pair.
    """
    text = str(instrument_id).strip()
    suffix = text.rsplit(".", 1)[-1].strip().upper() if "." in text else ""
    source = CATALOG.get(suffix)
    target = CATALOG.get(str(target_venue).strip().upper())
    if source is None:
        raise ValueError(f"{text!r} is not a catalog instrument id")
    if target is None:
        raise ValueError(f"venue {target_venue!r} is not in the venue catalog")
    if source.asset_class == "broker" or target.asset_class == "broker":
        raise ValueError(f"{text!r} cannot be translated onto {target.venue}")
    pair = source.split(text)
    if pair is None or source.instrument_id(*pair) != text:
        raise ValueError(f"{text!r} is not a reversible {source.venue} instrument id")
    translated = target.instrument_id(*pair)
    checked = target.split(translated)
    if checked is None or target.instrument_id(*checked) != translated:
        raise ValueError(f"{text!r} cannot be mapped to {target.venue}")
    return translated


def named_venue(text: str) -> str | None:
    """The catalog id of the venue ``text`` names, by its id or an alias, ignoring case and punctuation."""
    key = re.sub(r"[^A-Z0-9]+", "", str(text).upper())
    return next((name for name, profile in CATALOG.items()
                 if key and key in (name.replace("_", ""), *profile.aliases)), None)


def catalog_venues(purpose: str) -> list[str]:
    """Registered venues usable for ``purpose``: ``backtest`` or ``run``."""
    if purpose not in PURPOSES:
        raise ValueError(f"unknown purpose {purpose!r}")
    return [name for name, profile in CATALOG.items() if purpose == "run" or profile.backtest_data]


@dataclass(frozen=True)
class Withheld:
    """Where a venue is not offered. A venue absent from ``WITHHELD`` is offered everywhere."""

    # Not in the Dashboard's exchange pickers and refused for new runs; a run already on the venue
    # keeps its stop path.
    pickers: bool = False
    # Not named in a conversation either (the compatibility evidence a conversation reads).
    conversation: bool = False
    # No new credentials: saved ones are listed only so they can be deleted.
    credentials: bool = False


# The one statement of which known venues are held back, and where. Everything that hides or refuses
# a venue reads this table. A venue the product does not know (not in ``CATALOG``, no package under
# ``algorover.venues``) needs no entry: it is not shown or named anywhere, whatever a published
# package or the NautilusTrader wheel still says about it.
WITHHELD: Mapping[str, Withheld] = {
    # In the catalog; its adapter is not ready to offer.
    "KRAKEN": Withheld(pickers=True),
    # Not offered since 2026-11-14: the adapter ships in the NautilusTrader wheel, but the venue is not
    # in the catalog and no strategy runs on it. The compatibility evidence of every published strategy
    # lists it among the exchanges it was assessed against (always as not compatible), so it is kept
    # out of what a conversation reads as well.
    "ARCHITECT_AX": Withheld(pickers=True, conversation=True, credentials=True),
}


def withheld(venue: Any) -> Withheld:
    """Where ``venue`` is held back; nowhere for a venue without an entry."""
    return WITHHELD.get(str(venue).strip().upper(), Withheld())


def credentials_delete_only(venue: str) -> bool:
    """True when ``venue`` takes no new credentials and its saved ones can only be deleted."""
    return withheld(venue).credentials


def shown_on_dashboard(venue: str) -> bool:
    """False when ``venue`` (or any leg of a combined target) is not in the catalog or is withheld from
    the Dashboard."""
    parts = [part for part in str(venue).strip().upper().split("+") if part]
    return bool(parts) and all(part in CATALOG and not withheld(part).pickers for part in parts)


def dashboard_venues(venues: Any) -> list[str]:
    """``venues`` (any iterable) without the ones withheld from the Dashboard, in their order.

    Non-string items are dropped too, so a catalog payload field can be passed as is.
    """
    if not isinstance(venues, (list, tuple)):
        return []
    return [venue for venue in venues if isinstance(venue, str) and shown_on_dashboard(venue)]


def without_conversation_hidden_venues(strategy: Any) -> Any:
    """A catalog strategy as a conversation reads it: ``exchange_compatibility_evidence`` no longer
    names the exchanges outside the catalog or withheld from conversations (``WITHHELD``). Everything else is returned as it came;
    the input is not modified.
    """
    evidence = strategy.get("exchange_compatibility_evidence") if isinstance(strategy, dict) else None
    if not isinstance(evidence, dict):
        return strategy

    def kept(venue: Any) -> bool:
        if not isinstance(venue, str):
            return True
        return venue.strip().upper() in CATALOG and not withheld(venue).conversation

    cleaned = dict(evidence)
    for key in ("assessed_exchanges", "strategy_logic_compatible_exchanges"):
        if isinstance(evidence.get(key), list):
            cleaned[key] = [venue for venue in evidence[key] if kept(venue)]
    if isinstance(evidence.get("not_compatible_exchanges"), dict):
        cleaned["not_compatible_exchanges"] = {
            venue: reason for venue, reason in evidence["not_compatible_exchanges"].items() if kept(venue)}
    return {**strategy, "exchange_compatibility_evidence": cleaned}


def _benchmark(preset: Mapping[str, Any]) -> tuple[VenueProfile, Mapping[str, Any], list[Mapping[str, Any]]] | None:
    """The single catalog venue, its settings and its market rows, or ``None`` when the shape is not one venue."""
    backtest = preset.get("backtest")
    if not isinstance(backtest, Mapping):
        return None
    markets = backtest.get("markets")
    if not isinstance(markets, list) or not markets or not all(isinstance(market, Mapping) for market in markets):
        return None
    venues = {str(market.get("venue", "")).strip().upper() for market in markets}
    source = CATALOG.get(next(iter(venues))) if len(venues) == 1 else None
    settings = (backtest.get("venues") or {}).get(source.venue) if source else None
    if source is None or not isinstance(settings, Mapping):
        return None
    return source, settings, list(markets)


_ALPACA_ONLY_VENUE_KEYS = ("feed", "adjustment", "use_regular_trading_hours", "environment")
# Listing MIC → (Longbridge market, account currency). Unmapped MICs stay underived.
_BROKER_LISTING_MARKETS: Mapping[str, Mapping[str, tuple[str, str]]] = {
    "LONGBRIDGE": {
        "ARCA": ("US", "USD"), "NYSE": ("US", "USD"), "NASDAQ": ("US", "USD"),
        "AMEX": ("US", "USD"), "BATS": ("US", "USD"), "IEX": ("US", "USD"),
        "SEHK": ("HK", "HKD"), "XHKG": ("HK", "HKD"), "HKEX": ("HK", "HKD"), "HKSE": ("HK", "HKD"),
    },
}


def _derive_equity_variant(
    preset: Mapping[str, Any], source: VenueProfile, target: VenueProfile, settings: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Map a broker benchmark onto ``target``'s stock perpetuals, quoted and settled in USDT.

    The stock ticker fills the same template as a linear perpetual. Alpaca-only venue fields stay behind.
    Strategy instrument and bar fields are rewritten in their original order.
    """
    strategy = preset.get("strategy")
    markets = (preset.get("backtest") or {}).get("markets")
    if not isinstance(strategy, Mapping) or not isinstance(markets, list):
        return None
    instrument_map: dict[str, str] = {}
    bar_map: dict[str, str] = {}
    derived_markets: list[dict[str, Any]] = []
    for market in markets:
        if not isinstance(market, Mapping):
            return None
        original, bar_type = str(market.get("instrument_id", "")), str(market.get("bar_type", ""))
        pair = source.split(original)
        if pair is None:
            return None
        new_id = target.instrument_id(pair[0], "USDT")
        new_bar = new_id + bar_type[len(original):]
        instrument_map[original], bar_map[bar_type] = new_id, new_bar
        derived_markets.append({**market, "instrument_id": new_id, "bar_type": new_bar, "venue": target.venue})
    overrides: dict[str, Any] = {}
    for key, value in strategy.items():
        if not key.endswith(STRATEGY_OVERRIDE_SUFFIXES):
            continue
        rewritten = _rewrite(value, {**instrument_map, **bar_map})
        if rewritten is None:
            return None
        overrides[key] = rewritten
    account = {key: settings[key] for key in _ACCOUNT_KEYS_KEPT if key in settings}
    for key in _ALPACA_ONLY_VENUE_KEYS:
        account.pop(key, None)
    account["account_type"] = target.account_type
    account["base_currency"] = "USDT"
    if target.instrument_types:
        account["instrument_types"] = list(target.instrument_types)
    if target.product_types:
        account["product_types"] = list(target.product_types)
    if "maker_fee_bps" in settings or "taker_fee_bps" in settings:
        account["maker_fee_bps"], account["taker_fee_bps"] = target.maker_fee_bps, target.taker_fee_bps
    variant: dict[str, Any] = {"venues": {target.venue: account}, "markets": derived_markets}
    if overrides:
        variant["strategy"] = overrides
    return variant


def _derive_broker_variant(
    preset: Mapping[str, Any], source: VenueProfile, target: VenueProfile, settings: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Map a broker benchmark onto another broker's equity ids.

    Listing venues become the target's market codes. Alpaca-only feed fields stay behind;
    ``environment`` follows because both brokers use DEMO/LIVE. A mixed-currency basket,
    or a market whose currency is not the preset's, is not derived.
    """
    strategy = preset.get("strategy")
    markets = (preset.get("backtest") or {}).get("markets")
    listing_map = _BROKER_LISTING_MARKETS.get(target.venue)
    if not isinstance(strategy, Mapping) or not isinstance(markets, list) or not listing_map:
        return None
    instrument_map: dict[str, str] = {}
    bar_map: dict[str, str] = {}
    derived_markets: list[dict[str, Any]] = []
    currencies: set[str] = set()
    for market in markets:
        if not isinstance(market, Mapping):
            return None
        original, bar_type = str(market.get("instrument_id", "")), str(market.get("bar_type", ""))
        pair = source.split(original)
        mapped = listing_map.get(pair[1]) if pair is not None else None
        if pair is None or mapped is None:
            return None
        market_code, currency = mapped
        currencies.add(currency)
        new_id = target.instrument_id(pair[0], market_code)
        new_bar = new_id + bar_type[len(original):]
        instrument_map[original], bar_map[bar_type] = new_id, new_bar
        derived_markets.append({**market, "instrument_id": new_id, "bar_type": new_bar, "venue": target.venue})
    if len(currencies) != 1:
        return None
    currency = next(iter(currencies))
    source_currency = str(settings.get("base_currency", "")).upper()
    if source_currency and source_currency != currency:
        return None
    overrides: dict[str, Any] = {}
    for key, value in strategy.items():
        if not key.endswith(STRATEGY_OVERRIDE_SUFFIXES):
            continue
        rewritten = _rewrite(value, {**instrument_map, **bar_map})
        if rewritten is None:
            return None
        overrides[key] = rewritten
    account = {key: settings[key] for key in _ACCOUNT_KEYS_KEPT if key in settings}
    for key in _ALPACA_ONLY_VENUE_KEYS:
        account.pop(key, None)
    if "environment" in settings:
        account["environment"] = settings["environment"]
    account["account_type"] = target.account_type
    account["base_currency"] = currency
    if target.account_type == "CASH":
        account["default_leverage"] = 1.0
        account.pop("leverages", None)
    if "maker_fee_bps" in settings or "taker_fee_bps" in settings:
        account["maker_fee_bps"], account["taker_fee_bps"] = target.maker_fee_bps, target.taker_fee_bps
    variant: dict[str, Any] = {"venues": {target.venue: account}, "markets": derived_markets}
    if overrides:
        variant["strategy"] = overrides
    return variant


def derivable_markets(preset: Mapping[str, Any]) -> list[DerivableMarket] | None:
    """Benchmark markets that can be named again on another venue, or ``None``.

    The preset must use one catalog venue and bar data only. Each instrument reverses through that
    venue's own spelling and regenerates the original id. A broker benchmark yields
    ``(ticker, listing venue)`` with that ticker's bar types kept in order; anything else yields
    ``(base, quote)``.
    """
    found = _benchmark(preset)
    if found is None:
        return None
    source, _settings, markets = found
    grouped: dict[str, DerivableMarket] = {}
    order: list[str] = []
    for market in markets:
        if market.get("data_type", "bars") != "bars":
            return None
        original, bar_type = str(market.get("instrument_id", "")), str(market.get("bar_type", ""))
        pair = source.split(original)
        if pair is None or source.instrument_id(*pair) != original or not bar_type.startswith(original + "-"):
            return None
        if original not in grouped:
            order.append(original)
            if source.asset_class == "broker":
                grouped[original] = DerivableMarket(original, (bar_type,), ticker=pair[0], listing_mic=pair[1])
            else:
                grouped[original] = DerivableMarket(original, (bar_type,), base=pair[0], quote=pair[1])
            continue
        previous = grouped[original]
        grouped[original] = replace(previous, bar_types=previous.bar_types + (bar_type,))
    return [grouped[instrument] for instrument in order]


def derive_variant(preset: Mapping[str, Any], venue: str) -> dict[str, Any] | None:
    """The ``venue_variants`` entry for ``venue`` derived from the preset's benchmark markets.

    ``None`` when the venue is not registered or the preset is not one single-venue set of
    bar markets that the benchmark venue's naming can reverse exactly.
    """
    target = CATALOG.get(str(venue).strip().upper())
    backtest = preset.get("backtest")
    strategy = preset.get("strategy")
    if target is None or not isinstance(backtest, Mapping) or not isinstance(strategy, Mapping):
        return None
    markets = backtest.get("markets")
    if not isinstance(markets, list) or not markets or not all(isinstance(market, Mapping) for market in markets):
        return None
    venues = {str(market.get("venue", "")).strip().upper() for market in markets}
    source = CATALOG.get(next(iter(venues))) if len(venues) == 1 else None
    settings = (backtest.get("venues") or {}).get(source.venue) if source else None
    if source is None or not isinstance(settings, Mapping):
        return None
    # The USD label cannot tell whether the original benchmark was USDT or USDC, so no contract
    # on another exchange is guessed.
    if source.venue == "DYDX" and target.venue != "DYDX":
        return None
    # A crypto pair has no listing venue, so it cannot be rewritten as an equity. A broker
    # benchmark can move onto another broker when that broker names the listing venue.
    if target.asset_class == "broker":
        if (source.asset_class != "broker" or source.venue == target.venue
                or derivable_markets(preset) is None):
            return None
        return _derive_broker_variant(preset, source, target, settings)
    # A broker benchmark reverses to (ticker, listing venue). Mapping those tickers onto a crypto
    # venue's stock perpetuals is a separate step and stays off while ``maps_listed_equities`` is false.
    if source.asset_class == "broker":
        if derivable_markets(preset) is None or target.asset_class != "crypto" or not target.maps_listed_equities:
            return None
        return _derive_equity_variant(preset, source, target, settings)

    instrument_map: dict[str, str] = {}
    target_sources: dict[str, str] = {}
    bar_map: dict[str, str] = {}
    derived_markets: list[dict[str, Any]] = []
    for market in markets:
        if market.get("data_type", "bars") != "bars":
            return None
        original, bar_type = str(market.get("instrument_id", "")), str(market.get("bar_type", ""))
        pair = source.split(original)
        if pair is None or source.instrument_id(*pair) != original or not bar_type.startswith(original + "-"):
            return None
        if target.allowed_quotes and pair[1] not in target.allowed_quotes:
            return None
        new_id = target.instrument_id(*pair)
        # Several different benchmark contracts cannot be merged into the same dYdX contract, or
        # the strategy's subscription and order semantics would change.
        if target.venue == "DYDX" and new_id in target_sources and target_sources[new_id] != original:
            return None
        target_sources[new_id] = original
        new_bar = new_id + bar_type[len(original):]
        instrument_map[original], bar_map[bar_type] = new_id, new_bar
        derived_markets.append({**market, "instrument_id": new_id, "bar_type": new_bar, "venue": target.venue})

    overrides: dict[str, Any] = {}
    for key, value in strategy.items():
        if not key.endswith(STRATEGY_OVERRIDE_SUFFIXES):
            continue
        rewritten = _rewrite(value, {**instrument_map, **bar_map})
        if rewritten is None:
            return None
        overrides[key] = rewritten

    account = {key: settings[key] for key in _ACCOUNT_KEYS_KEPT if key in settings}
    account["account_type"] = target.account_type
    # A cash spot account cannot carry a futures leverage map. Nautilus rejects it at build.
    if target.account_type == "CASH":
        account["default_leverage"] = 1.0
        account.pop("leverages", None)
    if target.settle_currency:
        account["base_currency"] = target.settle_currency
    if target.instrument_types:
        account["instrument_types"] = list(target.instrument_types)
    if target.product_types:
        account["product_types"] = list(target.product_types)
    if target.venue == "DYDX" or "maker_fee_bps" in settings or "taker_fee_bps" in settings:
        account["maker_fee_bps"], account["taker_fee_bps"] = target.maker_fee_bps, target.taker_fee_bps
    variant: dict[str, Any] = {"venues": {target.venue: account}, "markets": derived_markets}
    if overrides:
        variant["strategy"] = overrides
    return variant


def derivable_venues(preset: Mapping[str, Any]) -> list[str]:
    """Catalog venues the preset can be derived to: not its benchmark venue, not declared, derivable."""
    backtest = preset.get("backtest")
    if not isinstance(backtest, Mapping):
        return []
    declared = backtest.get("venue_variants") or {}
    taken = {str(key).strip().upper() for key in declared} if isinstance(declared, Mapping) else set()
    taken |= {str(market.get("venue", "")).strip().upper() for market in backtest.get("markets") or []
              if isinstance(market, Mapping)}
    return [name for name in CATALOG if name not in taken and derive_variant(preset, name) is not None]


def with_derived_variant(preset: dict[str, Any], venue: str) -> dict[str, Any]:
    """``preset`` with the derived variant for ``venue`` injected into a copy, or ``preset`` itself.

    Unchanged when ``venue`` is the benchmark venue, already declared explicitly (the explicit
    entry wins), or cannot be derived, so every caller keeps today's behaviour for those.
    """
    name = str(venue).strip().upper()
    backtest = preset.get("backtest")
    if not isinstance(backtest, Mapping):
        return preset
    declared = backtest.get("venue_variants") or {}
    if not isinstance(declared, Mapping) or name in {str(key).strip().upper() for key in declared}:
        return preset
    if {str(market.get("venue", "")).strip().upper() for market in backtest.get("markets") or [] if isinstance(market, Mapping)} == {name}:
        return preset
    variant = derive_variant(preset, name)
    if variant is None:
        return preset
    return {**preset, "backtest": {**backtest, "venue_variants": {**declared, name: variant}}}


def _profile(venue: str) -> VenueProfile:
    profile = CATALOG.get(str(venue).strip().upper())
    if profile is None:
        raise ValueError(f"venue {venue!r} is not in the venue catalog")
    return profile


def _rewrite(value: Any, mapping: Mapping[str, str]) -> Any:
    """``value`` with every id replaced; ``None`` when a string is not one of the preset's own ids."""
    if isinstance(value, str):
        return mapping.get(value)
    if isinstance(value, list):
        items = [_rewrite(item, mapping) for item in value]
        return None if any(item is None for item in items) else items
    return None
