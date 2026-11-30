"""Coinbase International profile: environments, credential fields and client order id rules."""

from __future__ import annotations

# Only live trading takes credentials: there is no demo environment to sign in to.
CREDENTIAL_MODES = ("live",)
