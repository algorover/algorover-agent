"""Verify that a strategy that actually receives the Host auto context does not keep running after losing its model."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from algorover.trading_engine.node import strategy_state


class DydxDcaAutoResumeGuardTests(unittest.TestCase):
    def test_real_host_context_guards_dydx_but_not_first_or_other_venues(self):
        strategies_root = str(Path(__file__).resolve().parents[4] / "strategies")
        with patch.object(sys, "path", [strategies_root, *sys.path]):
            from strategies.netting_dca_test.model import D, Rules, Settings, TestModel
            from strategies.netting_dca_test.strategy import NettingDcaTest, NettingDcaTestConfig, NettingTestExecution
            from nautilus_trader.model.data import BarType
            from nautilus_trader.model.identifiers import InstrumentId

            def startup(venue, quote, settlement, context, restored=None):
                identifier = f"BTC-USD-PERP.{venue}"
                config = SimpleNamespace(instrument_id=identifier, bar_type="test", oms_type="NETTING",
                    initial_capital=10000, minimum_account_balance=100, leverage=1, order_fraction=.01,
                    decision_interval_seconds=60, max_bar_age_seconds=60, order_timeout_seconds=120,
                    take_profit_fraction=.003, stop_loss_fraction=.01, max_drawdown_fraction=.2, max_hold_seconds=3600)
                instrument = SimpleNamespace(is_inverse=False, quote_currency=quote,
                    get_settlement_currency=lambda: settlement, multiplier="1", size_increment="0.001",
                    min_quantity=None, min_notional=None, taker_fee="0.0005")
                owner = SimpleNamespace(config=config, instrument_id=identifier,
                    cache=SimpleNamespace(instrument=lambda _: instrument, positions_open=lambda: [], orders_open=lambda: []),
                    mode="dca", event=lambda *args, **kwargs: None, validate_market_config=lambda: None,
                    subscribe_bars=lambda _: None, started=False, _saved_state=None, algorover_context=context)
                if restored is not None:
                    # Use the fields Host auto really restored, simulating an old snapshot injecting restore attributes.
                    owner._saved_state = restored._saved_state
                    owner._saved_state_sha256 = restored._saved_state_sha256
                NettingTestExecution.on_start(owner)
                return owner

            config = NettingDcaTestConfig(instrument_id=InstrumentId.from_str('BTC-USD-PERP.DYDX'),
                bar_type=BarType.from_str('BTC-USD-PERP.DYDX-1-MINUTE-LAST-EXTERNAL'),
                initial_capital=10000, leverage=1, order_fraction=0.01, max_equivalent_leverage=1)
            source = NettingDcaTest(config)
            source.model = TestModel(Settings('dca', D('1000')), Rules(D('1'), D('0.001')))
            source.last_bar_ts = 42
            kind, payload = strategy_state.capture(source, "auto")
            target = NettingDcaTest(config)
            strategy_state.restore(target, kind, payload)
            self.assertIsNone(target.model)  # A real auto restore does not rebuild TestModel.
            context_owner = SimpleNamespace()
            strategy_state.set_context(context_owner, resumed=True, segment_id="segment", adopted_instruments=[],
                                       instance_id="instance", package_digest="digest")
            with self.assertRaisesRegex(ValueError, "DYDX_RESUME_REQUIRES_VERIFIED_CHECKPOINT"):
                startup("DYDX", "USD", "USDC", context=context_owner.algorover_context)
            # The flat snapshot comes from the real on_save/on_load; neither an auto restore nor a forged
            # check value counts as account proof.
            source.on_load(source.on_save())
            with patch.object(NettingTestExecution, "_restore_model", side_effect=AssertionError("unverified account")):
                with self.assertRaisesRegex(ValueError, "DYDX_RESUME_REQUIRES_VERIFIED_CHECKPOINT"):
                    startup("DYDX", "USD", "USDC", context=context_owner.algorover_context, restored=source)
            source._saved_state_sha256 = "forged"
            kind, payload = strategy_state.capture(source, "auto")
            strategy_state.restore(target, kind, payload)
            self.assertIsInstance(target._saved_state, dict)
            self.assertIsInstance(target._saved_state_sha256, str)
            self.assertEqual(target._saved_state_sha256, "forged")
            with patch.object(NettingTestExecution, "_restore_model", side_effect=AssertionError("untrusted model")):
                with self.assertRaisesRegex(ValueError, "DYDX_RESUME_REQUIRES_VERIFIED_CHECKPOINT"):
                    startup("DYDX", "USD", "USDC", context=context_owner.algorover_context, restored=target)
            # A new keep-position resume of the DCA strategy likewise cannot use an old auto attribute
            # snapshot to bypass the full model check.
            with self.assertRaisesRegex(ValueError, "KEEP_CHECKPOINT_REQUIRED"):
                startup("BINANCE", "USDT", "USDT", context=context_owner.algorover_context)
            strategy_state.set_context(context_owner, resumed=False, segment_id="first", adopted_instruments=[],
                                       instance_id="instance", package_digest="digest")
            self.assertTrue(startup("DYDX", "USD", "USDC", context=context_owner.algorover_context).started)


if __name__ == "__main__":
    unittest.main()
