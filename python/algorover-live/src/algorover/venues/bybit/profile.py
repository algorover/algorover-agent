"""Bybit profile: environments, credential fields and client order id rules."""

from __future__ import annotations

# The adapter's own names for the demo and production environments (``environment.adapter_environment``).
LIVE_ENVIRONMENT = "MAINNET"

# The largest receive window the venue documents for signed REST calls (``environment.open_api_recv_window_ms``).
RECV_WINDOW_LIMIT_MS = 60_000
