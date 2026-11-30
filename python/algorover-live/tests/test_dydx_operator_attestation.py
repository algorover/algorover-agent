"""dYdX uses the ordinary start/resume parameters and still verifies the frozen account identity."""

from unittest.mock import patch

from algorover_core.trading.protocol import ProtocolError
from test_trading_engine import EngineFixture


class DydxOrdinaryStartTests(EngineFixture):
    def setUp(self):
        super().setUp()
        self.engine = self.make_engine(venue="DYDX", key="ta_" + "2" * 32)
        self.identity = {"wallet_address": "dydx1test", "subaccount": 0, "signer_address": "dydx1signer"}

    def _start(self):
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.identity):
            ref = self.command("instance.prepare", "prepare-" + "x" * 16,
                               mode="demo", venue="DYDX", preset="default")["result"]["prepared_ref"]
            return self.command("instance.start", "start-" + "x" * 16, prepared_ref=ref)["result"]["instance_id"]

    def test_ordinary_start_and_resume_require_no_special_declaration(self):
        instance = self._start()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.identity):
            self.command("instance.set_desired", "resume-" + "x" * 16, instance_id=instance, desired="running")
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM events WHERE type = ?",
                                                       ("dydx.exclusive_operator_attested",)), [])

    def test_resume_rechecks_frozen_account_without_extra_flags(self):
        instance = self._start()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value={**self.identity, "subaccount": 1}):
            with self.assertRaises(ProtocolError):
                self.command("instance.set_desired", "bad-resume-" + "x" * 16,
                             instance_id=instance, desired="running")

    def test_other_venue_uses_ordinary_start(self):
        self.engine = self.make_engine(venue="BINANCE", key="ta_" + "3" * 32)
        ref = self.command("instance.prepare", "prepare-binance-" + "x" * 16,
                           mode="demo", venue="BINANCE", preset="default")["result"]["prepared_ref"]
        self.command("instance.start", "start-binance-" + "x" * 16, prepared_ref=ref)
