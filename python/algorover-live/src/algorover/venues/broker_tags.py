"""Venue broker IDs carried on AlgoRover's orders.

The exchanges pay API broker rebates on orders that carry the broker's ID. This module is
the only place the IDs live: changing one, or adding a venue whose adapter already reads
``broker_id``, is an edit here and needs no NautilusTrader rebuild. The venues read the ID
in one of two ways:

- From the client order ID (Binance): ``newClientOrderId`` (``clientAlgoId`` for conditional
  futures orders) starts with ``x-<broker ID>`` and is shorter than 36 characters. Spot (the
  spot endpoints AlgoRover's ``MARGIN`` records trade on) and futures (USD-M and COIN-M) each
  have their own ID. The prefix is part of the Nautilus client order ID itself
  (``client_order_id_prefix``), so placing, cancelling, querying and reconciling an order
  all carry it unchanged.
- From the request (Bybit, Bitget, Gate.io, OKX): the adapter's ``broker_id`` exec client
  config puts the ID in a header of the order requests (Bybit ``Referer``, Bitget
  ``X-CHANNEL-API-CODE``, Gate.io ``X-Gate-Channel-Id``) and in the websocket order message.
  OKX has no header: the ID is the ``tag`` field of each order, spread order and algo order
  placement, over HTTP and websocket.

Whether a fill earns a rebate also depends on the user's account (for Binance: registered
after the broker ID was issued and without another referrer's code); no code here can
change that.
"""

from __future__ import annotations

from typing import Any

BINANCE_SPOT_BROKER_ID = "GXFZ7RNA"
BINANCE_FUTURES_BROKER_ID = "3he7VXNy"

# Sent by the venue adapter itself, from ``broker_id`` on its exec client config.
EXEC_CLIENT_BROKER_IDS: dict[str, str] = {
    "BYBIT": "Vp001243",
    "BITGET": "2u943",
    # Gate.io: shorter than 20 characters, lowercase letters and digits only.
    "GATEIO": "algorover",
    # OKX broker code: the order ``tag``, at most 16 letters and digits.
    "OKX": "45a330ca5680BCDE",
}

# Binance: "the length of newClientOrderId should be less than 36 characters" (API Broker Integration Guide).
CLIENT_ORDER_ID_LIMIT = 35
# The compact Nautilus form after the prefix: -{order_id_tag}-{unix ms, 8 base36 digits
# until 2059}-{count, up to 4 base36 digits}.
_TIMESTAMP_DIGITS = 8
_COUNT_DIGITS = 4


def client_order_id_prefix(adapter: str, exec_config: Any) -> str | None:
    """The client order ID prefix for orders sent through ``exec_config`` (None: no prefix)."""
    if adapter.strip().upper() != "BINANCE":
        return None
    account_type = getattr(exec_config, "account_type", None)
    broker_id = BINANCE_FUTURES_BROKER_ID if getattr(account_type, "is_futures", False) else BINANCE_SPOT_BROKER_ID
    return f"x-{broker_id}"


def exec_client_broker_id(adapter: str) -> str | None:
    """The ``broker_id`` for ``adapter``'s exec client config (None: the venue reads none)."""
    return EXEC_CLIENT_BROKER_IDS.get(adapter.strip().upper())


def longest_client_order_id(prefix: str, order_id_tag: str) -> int:
    """Length of the longest client order ID Nautilus generates with ``prefix`` and ``order_id_tag``."""
    return len(prefix) + 1 + len(order_id_tag) + 1 + _TIMESTAMP_DIGITS + 1 + _COUNT_DIGITS
