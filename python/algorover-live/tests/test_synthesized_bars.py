"""A candle the venue does not stream is subscribed using the command identifier Nautilus stores."""

from __future__ import annotations

from types import SimpleNamespace
from unittest import TestCase

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.data.messages import SubscribeBars
from nautilus_trader.data.messages import UnsubscribeBars
from nautilus_trader.live.data_client import LiveMarketDataClient
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import ClientId

import algorover.venues.synthesized_bars as synthesized


_TARGET = "ETH_USDT-PERP.GATEIO-3-MINUTE-LAST-EXTERNAL"
_SOURCE = "ETH_USDT-PERP.GATEIO-1-MINUTE-LAST-EXTERNAL"
_HOOKS = ("subscribe_bars", "unsubscribe_bars", "request_bars", "_handle_data", "_handle_bars")


def _command(kind, command_id: UUID4, ts_init: int):
    return kind(
        bar_type=BarType.from_str(_TARGET),
        client_id=ClientId("GATEIO"),
        venue=None,
        command_id=command_id,
        ts_init=ts_init,
    )


class SynthesizedBarSubscriptionTests(TestCase):
    def setUp(self) -> None:
        self._originals = {name: getattr(LiveMarketDataClient, name) for name in _HOOKS}
        self.subscribed: list = []
        self.unsubscribed: list = []
        LiveMarketDataClient.subscribe_bars = lambda _self, command: self.subscribed.append(command)
        LiveMarketDataClient.unsubscribe_bars = lambda _self, command: self.unsubscribed.append(command)
        synthesized._INSTALLED = False
        synthesized.install_synthesized_bars()
        self.client = SimpleNamespace(_log=SimpleNamespace(info=lambda *_args, **_kwargs: None))

    def tearDown(self) -> None:
        for name, method in self._originals.items():
            setattr(LiveMarketDataClient, name, method)
        synthesized._INSTALLED = False

    def test_three_minute_subscription_uses_the_parent_command_identifier(self) -> None:
        command = _command(SubscribeBars, UUID4(), 1)

        LiveMarketDataClient.subscribe_bars(self.client, command)

        self.assertEqual([str(item.bar_type) for item in self.subscribed], [_SOURCE])
        self.assertEqual(self.subscribed[0].id, command.id)

    def test_three_minute_unsubscribe_uses_the_parent_command_identifier(self) -> None:
        LiveMarketDataClient.subscribe_bars(self.client, _command(SubscribeBars, UUID4(), 1))
        command = _command(UnsubscribeBars, UUID4(), 2)

        LiveMarketDataClient.unsubscribe_bars(self.client, command)

        self.assertEqual([str(item.bar_type) for item in self.unsubscribed], [_SOURCE])
        self.assertEqual(self.unsubscribed[0].id, command.id)
