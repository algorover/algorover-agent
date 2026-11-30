"""Request bodies for the order types the exchange documents and the adapter now sends."""

from __future__ import annotations

import unittest
from decimal import Decimal
from types import SimpleNamespace

from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.enums import OrderType

from nautilus_trader.adapters.alpaca.orders import apply_order_prices
from nautilus_trader.adapters.alpaca.orders import attach_bracket
from nautilus_trader.adapters.bitget.trade_http import attach_preset_protection
from nautilus_trader.adapters.bitget.trade_http import book_order_body
from nautilus_trader.adapters.bitget.trade_http import modify_trigger_body
from nautilus_trader.adapters.bitget.trade_http import sign
from nautilus_trader.adapters.bitget.trade_http import trailing_order_body
from nautilus_trader.adapters.bitget.trade_http import trigger_order_body
from nautilus_trader.adapters.gateio.conditional import price_order_body
from nautilus_trader.adapters.gateio.conditional import trigger_rule


class OfficialOrderBodyTests(unittest.TestCase):
    def test_bitget_sign_matches_the_documented_prehash(self) -> None:
        signature = sign(
            "test-secret", "1659076670000", "get",
            "/api/v3/market/instruments", "category=USDT-FUTURES", "",
        )
        self.assertEqual(signature, "Tw+FO0HmA917gaz+ltZA3ARr/yjWpv9PPeU0P3nKn6E=")

    def test_bitget_stop_market_is_a_trigger_and_a_bracket_is_preset_protection(self) -> None:
        trigger = trigger_order_body(
            category="USDT-FUTURES", symbol="BTCUSDT", side="sell", qty="1",
            order_type=OrderType.STOP_MARKET, trigger_price="90000", limit_price=None,
            reduce_only=True, pos_side=None,
        )
        self.assertEqual(trigger["type"], "trigger")
        self.assertEqual(trigger["triggerPrice"], "90000")
        self.assertEqual(trigger["triggerOrderType"], "market")
        self.assertNotIn("triggerOrderPrice", trigger)
        self.assertNotIn("clientOid", trigger)
        self.assertEqual(trigger["reduceOnly"], "yes")

        body = book_order_body(
            category="USDT-FUTURES", symbol="BTCUSDT", side="buy", order_type="market",
            qty="1", time_in_force="ioc", client_oid="entry", price=None,
            reduce_only=False, pos_side=None, margin_mode=None,
        )
        attach_preset_protection(body, take_profit="110000", stop_loss="90000", stop_limit=None)
        self.assertEqual(body["takeProfit"], "110000")
        self.assertEqual(body["tpOrderType"], "limit")
        self.assertEqual(body["stopLoss"], "90000")
        self.assertEqual(body["slOrderType"], "market")
        self.assertEqual(
            modify_trigger_body(order_id="1", trigger_price="91000", limit_price=None, qty=None),
            {"orderId": "1", "triggerPrice": "91000"},
        )

    def test_bitget_trailing_stop_uses_the_documented_parameter_names(self) -> None:
        body = trailing_order_body(
            category="USDT-FUTURES", symbol="BTCUSDT", side="sell", qty="1",
            order_type=OrderType.TRAILING_STOP_MARKET, activation_price="100000",
            trail_type="ratio", trail_variance="1", limit_price=None,
            reduce_only=True, pos_side=None,
        )
        params = body["trailingStopParams"][0]
        self.assertEqual(body["type"], "trailing_stop")
        self.assertEqual(params["activationPrice"], "100000")
        self.assertEqual(params["trailType"], "ratio")
        self.assertEqual(params["trailVariance"], "1")
        self.assertEqual(params["preOrderType"], "market")

    def test_gate_stop_and_touch_orders_use_opposite_rules(self) -> None:
        self.assertEqual(trigger_rule(OrderType.STOP_MARKET, OrderSide.SELL), 2)
        self.assertEqual(trigger_rule(OrderType.STOP_MARKET, OrderSide.BUY), 1)
        self.assertEqual(trigger_rule(OrderType.MARKET_IF_TOUCHED, OrderSide.BUY), 2)
        # Consistent with the Decimal contract-quantity contract of the current executor's _signed_size;
        # integers are still encoded as JSON integers.
        body = price_order_body(
            contract="BTC_USDT", size=Decimal("-1"), price="0", trigger_price="90000",
            rule=2, reduce_only=True, text="t-stop", tif="ioc",
        )
        self.assertEqual(body["initial"]["price"], "0")
        self.assertEqual(body["initial"]["size"], -1)
        self.assertEqual(body["trigger"]["rule"], 2)
        self.assertEqual(body["trigger"]["strategy_type"], 0)

    def test_alpaca_stop_and_bracket_use_the_documented_fields(self) -> None:
        stop = SimpleNamespace(
            order_type=OrderType.STOP_MARKET, has_price=False, trigger_price="210",
            trailing_offset_type=None,
        )
        body: dict = {}
        apply_order_prices(body, stop, None)
        self.assertEqual(body, {"stop_price": "210"})
        entry: dict = {"type": "market"}
        take_profit = SimpleNamespace(price="215")
        stop_loss = SimpleNamespace(order_type=OrderType.STOP_MARKET, trigger_price="190", has_price=False)
        attach_bracket(entry, take_profit, stop_loss)
        self.assertEqual(entry["order_class"], "bracket")
        self.assertEqual(entry["take_profit"], {"limit_price": "215"})
        self.assertEqual(entry["stop_loss"], {"stop_price": "190"})


if __name__ == "__main__":
    unittest.main()
