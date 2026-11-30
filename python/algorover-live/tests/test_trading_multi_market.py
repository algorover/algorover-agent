"""One strategy on several markets of one venue: risk coupling, signal-only markets, shared exposure limit.

Unit level, with the intent gateway on a real Nautilus kernel (BacktestEngine) and two instruments;
``test_trading_multi_market_process`` runs the same subject on the real engine process.
"""

from __future__ import annotations

from decimal import Decimal
import unittest

from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig, StrategyConfig
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.trading.strategy import Strategy

from algorover.trading_engine.rules import risk
from algorover.trading_engine.node.gateway import IntentGateway, StrategyBinding
from algorover_backtest_core.order_sizing import ExposureGuard
from test_trading_gateway import _Engine

BTC_INSTRUMENT = TestInstrumentProvider.btcusdt_perp_binance()
ETH_INSTRUMENT = TestInstrumentProvider.ethusdt_perp_binance()
BTC, ETH = str(BTC_INSTRUMENT.id), str(ETH_INSTRUMENT.id)
PRICES = {BTC: ("10000.0", "10000.1"), ETH: ("1000.00", "1000.01")}


class RiskCouplingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.reasons = risk.RiskReasons([{"code": "market_data_stale", "scope": BTC}])

    def decide(self, instrument: str, *, all_markets: bool, reduce_only: bool = False, is_cancel: bool = False):
        return risk.decide_strategy_intent(self.reasons, instrument, reduce_only=reduce_only, is_cancel=is_cancel,
                                           all_markets=all_markets)

    def test_by_default_each_market_answers_for_itself(self) -> None:
        self.assertEqual(self.decide(BTC, all_markets=False), "opening_blocked")
        self.assertIsNone(self.decide(ETH, all_markets=False))
        projected = risk.summary(self.reasons, instruments=[BTC, ETH])
        self.assertEqual(projected["restrictions"], [{"scope": BTC, "mode": "reduce_only"}])

    def test_all_markets_blocks_openings_everywhere_but_not_closing_or_cancelling(self) -> None:
        self.assertEqual(self.decide(ETH, all_markets=True), "opening_blocked")
        self.assertIsNone(self.decide(ETH, all_markets=True, reduce_only=True))
        self.assertIsNone(self.decide(ETH, all_markets=True, is_cancel=True))
        projected = risk.summary(self.reasons, instruments=[BTC, ETH], all_markets=True)
        self.assertEqual(projected["restrictions"], [{"scope": BTC, "mode": "reduce_only"}, {"scope": ETH, "mode": "reduce_only"}])
        self.assertEqual(projected["reasons"], [{"code": "market_data_stale", "scope": BTC}])

    def test_a_halted_market_halts_only_itself_and_makes_the_others_reduce_only(self) -> None:
        reasons = risk.RiskReasons([{"code": "instrument_not_trading", "scope": BTC}])
        self.assertEqual(risk.decide_strategy_intent(reasons, BTC, reduce_only=False, is_cancel=True), "strategy_halted")
        self.assertIsNone(risk.decide_strategy_intent(reasons, ETH, reduce_only=False, is_cancel=True, all_markets=True))
        self.assertEqual(risk.decide_strategy_intent(reasons, ETH, reduce_only=False, is_cancel=False, all_markets=True),
                         "opening_blocked")
        projected = risk.summary(reasons, instruments=[BTC, ETH], all_markets=True)
        self.assertEqual(projected["restrictions"], [{"scope": BTC, "mode": "halted"}, {"scope": ETH, "mode": "reduce_only"}])

    def test_nothing_restricted_is_unchanged_by_the_declaration(self) -> None:
        clear = risk.RiskReasons()
        self.assertIsNone(risk.decide_strategy_intent(clear, ETH, reduce_only=False, is_cancel=False, all_markets=True))
        self.assertEqual(risk.summary(clear, instruments=[BTC, ETH], all_markets=True),
                         risk.summary(clear, instruments=[BTC, ETH]))


class _Basket(Strategy):
    """Runs one scripted step per BTC quote and records what was denied."""

    def __init__(self, steps: list) -> None:
        super().__init__(StrategyConfig(order_id_tag="001"))
        self.steps = list(steps)
        self.denied: list[tuple[str, str]] = []
        self.filled: list[str] = []

    def on_start(self) -> None:
        self.subscribe_quote_ticks(BTC_INSTRUMENT.id)
        self.subscribe_quote_ticks(ETH_INSTRUMENT.id)

    def on_quote_tick(self, tick: QuoteTick) -> None:
        if tick.instrument_id == BTC_INSTRUMENT.id and self.steps:
            self.steps.pop(0)(self)

    def on_order_denied(self, event) -> None:
        self.denied.append((str(event.instrument_id), event.reason))

    def on_order_filled(self, event) -> None:
        self.filled.append(str(event.instrument_id))

    def market(self, instrument, side: OrderSide, quantity: str, reduce_only: bool = False) -> None:
        self.submit_order(self.order_factory.market(instrument.id, side, Quantity.from_str(quantity), reduce_only=reduce_only))


class _RiskyEngine(_Engine):
    def __init__(self, reasons: risk.RiskReasons) -> None:
        super().__init__()
        self.reasons = reasons
        self.notes: list[tuple] = []

    def risk_for(self, instance_id: str) -> risk.RiskReasons:
        return self.reasons

    def note(self, *args) -> None:
        self.notes.append(args)


def _quotes(count: int) -> list[QuoteTick]:
    ticks = []
    for index in range(count):
        for offset, instrument in enumerate((ETH_INSTRUMENT, BTC_INSTRUMENT)):  # ETH first: BTC's tick runs the step
            bid, ask = PRICES[str(instrument.id)]
            ts = (index + 1) * 1_000_000_000 + offset
            ticks.append(QuoteTick(instrument.id, Price.from_str(bid), Price.from_str(ask),
                                   Quantity.from_str("10.000"), Quantity.from_str("10.000"), ts, ts))
    return ticks


def _run(strategy: _Basket, *, reasons: risk.RiskReasons | None = None, guard: ExposureGuard | None = None,
         signal: frozenset[str] = frozenset(), all_markets: bool = False) -> _RiskyEngine:
    engine = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True)))
    engine.add_venue(Venue("BINANCE"), oms_type=OmsType.NETTING, account_type=AccountType.MARGIN,
                     base_currency=USDT, starting_balances=[Money(10_000, USDT)], default_leverage=Decimal(1))
    engine.add_instrument(BTC_INSTRUMENT)
    engine.add_instrument(ETH_INSTRUMENT)
    engine.add_data(_quotes(len(strategy.steps) + 2))
    engine.add_strategy(strategy)
    trading = _RiskyEngine(reasons or risk.RiskReasons())
    IntentGateway(engine.kernel, trading, [StrategyBinding(
        "inst-1", str(strategy.id), (BTC, ETH), guard, signal_instruments=signal, opening_requires_all=all_markets)]).install()
    try:
        engine.run()
    finally:
        engine.dispose()
    return trading


def _stale(instrument: str) -> risk.RiskReasons:
    return risk.RiskReasons([{"code": "market_data_stale", "scope": instrument}])


class GatewayMultiMarketTests(unittest.TestCase):
    def test_a_basket_keeps_trading_the_markets_that_are_fine(self) -> None:
        """The default (no declaration): BTC is stale, ETH still opens."""
        strategy = _Basket([lambda s: s.market(ETH_INSTRUMENT, OrderSide.BUY, "0.100"),
                            lambda s: s.market(BTC_INSTRUMENT, OrderSide.BUY, "0.010")])
        _run(strategy, reasons=_stale(BTC))
        self.assertEqual(strategy.filled, [ETH])
        self.assertEqual(strategy.denied, [(BTC, "market_data_stale")])

    def test_all_markets_refuses_an_opening_while_another_market_is_restricted(self) -> None:
        strategy = _Basket([lambda s: s.market(ETH_INSTRUMENT, OrderSide.BUY, "0.100")])
        trading = _run(strategy, reasons=_stale(BTC), all_markets=True)
        self.assertEqual(strategy.filled, [])
        self.assertEqual(strategy.denied, [(ETH, "market_data_stale")])
        self.assertEqual(trading.intent_payloads, [])  # denied before anything was journaled
        blocked = [args for args in trading.notes if args[0] == "strategy.order_blocked"]
        self.assertEqual(blocked[0][2]["blocking_instrument_id"], BTC)
        self.assertEqual(blocked[0][2]["instrument_id"], ETH)

    def test_all_markets_still_lets_the_strategy_close(self) -> None:
        reasons = risk.RiskReasons()
        strategy = _Basket([lambda s: s.market(ETH_INSTRUMENT, OrderSide.BUY, "0.100"),
                            lambda s: (reasons.add("market_data_stale", BTC),
                                       s.market(ETH_INSTRUMENT, OrderSide.SELL, "0.100", reduce_only=True))])
        _run(strategy, reasons=reasons, all_markets=True)
        self.assertEqual(strategy.filled, [ETH, ETH])
        self.assertEqual(strategy.denied, [])

    def test_a_signal_market_takes_no_strategy_orders(self) -> None:
        strategy = _Basket([lambda s: s.market(BTC_INSTRUMENT, OrderSide.BUY, "0.010"),
                            lambda s: s.market(ETH_INSTRUMENT, OrderSide.BUY, "0.100")])
        trading = _run(strategy, signal=frozenset({BTC}))
        self.assertEqual(strategy.denied, [(BTC, "signal_instrument_order")])
        self.assertEqual(strategy.filled, [ETH])
        self.assertEqual([intent["instrument_id"] for intent in trading.intent_payloads], [ETH])

    def test_the_exposure_limit_counts_every_market(self) -> None:
        """Equity 10000, limit 100 %: 0.5 BTC (5000) and 4 ETH (4000) fit, another 0.2 BTC (2000) does not."""
        guard = ExposureGuard(leverage=1.0, max_total_exposure_fraction=1.0, max_equivalent_leverage=1.0)
        strategy = _Basket([lambda s: s.market(BTC_INSTRUMENT, OrderSide.BUY, "0.500"),
                            lambda s: s.market(ETH_INSTRUMENT, OrderSide.BUY, "4.000"),
                            lambda s: s.market(BTC_INSTRUMENT, OrderSide.BUY, "0.200")])
        _run(strategy, guard=guard)
        self.assertEqual(strategy.filled, [BTC, ETH])
        self.assertEqual(strategy.denied, [(BTC, "exposure_limit")])


if __name__ == "__main__":
    unittest.main()
