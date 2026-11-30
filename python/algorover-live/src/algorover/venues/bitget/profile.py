"""Bitget profile: environments, credential fields and client order id rules."""

from __future__ import annotations

# Bitget accepts ``clientOid`` values up to 32 characters. The default hyphenated Nautilus
# form reaches 33 characters once the four-digit order counter is used, so Bitget must use
# the compact form as well.
CLIENT_ORDER_ID_LIMIT = 32
