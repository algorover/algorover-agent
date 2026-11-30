"""Binance profile: environments, credential fields and client order id rules."""

from __future__ import annotations

import re

# The largest receive window the venue documents for signed REST calls (``environment.open_api_recv_window_ms``).
RECV_WINDOW_LIMIT_MS = 60_000

# Binance refuses a restricted location with this text rather than HTTP 451 (``market_data_access``).
RESTRICTED_LOCATION_TEXT = re.compile(r"restricted location", re.IGNORECASE)
