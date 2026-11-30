from __future__ import annotations

import unittest

from algorover.trading_engine.rules import risk, state


BTC = "BTCUSDT-PERP.BINANCE"
SOL = "SOLUSDT-PERP.BINANCE"


class RiskVisibilityTests(unittest.TestCase):
    def test_projection_matches_the_instrument_order_gate(self) -> None:
        reasons = risk.RiskReasons([{"code": "order_unresolved", "scope": BTC}])
        projected = risk.summary(reasons, instruments=[SOL])
        self.assertEqual(projected, {"mode": "normal", "reasons": [], "restrictions": []})
        self.assertIsNone(risk.decide_strategy_intent(reasons, SOL, reduce_only=False, is_cancel=False))

    def test_multiple_markets_keep_their_actual_restrictions(self) -> None:
        reasons = risk.RiskReasons([{"code": "order_unresolved", "scope": BTC},
                                    {"code": "instrument_not_trading", "scope": SOL}])
        projected = risk.summary(reasons, instruments=[SOL, BTC])
        self.assertEqual(projected["restrictions"], [{"scope": BTC, "mode": "reduce_only"},
                                                      {"scope": SOL, "mode": "halted"}])
        reasons.clear("instrument_not_trading", SOL)
        self.assertEqual(risk.summary(reasons, instruments=[SOL, BTC])["mode"], "reduce_only")
        reasons.clear("order_unresolved", BTC)
        self.assertEqual(risk.summary(reasons, instruments=[SOL, BTC])["restrictions"], [])

    def test_global_risk_applies_to_every_declared_market(self) -> None:
        projected = risk.summary(risk.RiskReasons([{"code": "manual_halt", "scope": "*"}]),
                                 instruments=[SOL, BTC])
        self.assertEqual(projected["restrictions"], [{"scope": BTC, "mode": "halted"},
                                                      {"scope": SOL, "mode": "halted"}])

    def test_failed_instance_recovery_uses_the_existing_retry_rules(self) -> None:
        row = {"instance_id": "si_recovery", "strategy_slug": "strategy", "strategy_version": "1",
               "mode": "demo", "desired": "running", "actual": "failed", "actual_reason": "strategy_error",
               "risk_mode": "normal", "risk_reasons": [], "updated_at": "2026-10-09T00:00:00Z",
               "failure_count": 1}
        self.assertEqual(state.instance_state(row, halted_manually=False)["actual"]["recovery"]["mode"], "automatic")
        row["failure_count"] = state.RETRY_LIMIT
        recovery = state.instance_state(row, halted_manually=False)["actual"]["recovery"]
        self.assertEqual(recovery, {"mode": "manual", "exhausted": True})
        row.update(actual_reason="strategy_state_invalid", failure_count=0)
        self.assertEqual(state.instance_state(row, halted_manually=False)["actual"]["recovery"],
                         {"mode": "manual", "exhausted": False})
