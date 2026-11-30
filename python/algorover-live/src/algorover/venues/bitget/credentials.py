"""Bitget steps of the credential check: error codes, permissions and the private stream login."""

from __future__ import annotations

from typing import Any
from algorover.venues import credential_check
import re


# Bitget REST codes ("Bitget API error <code>: <msg>").
CODES = {
    "40001": "authentication_failed", "40002": "authentication_failed", "40003": "authentication_failed",
    "40006": "authentication_failed", "40009": "authentication_failed", "40010": "authentication_failed",
    "40011": "authentication_failed", "40012": "authentication_failed", "40037": "authentication_failed",
    "40004": "timestamp_rejected", "40005": "timestamp_rejected", "40008": "timestamp_rejected",
    "40014": "permission_missing",      # "Incorrect permissions": Bitget has no endpoint that says which
    "40018": "ip_not_allowed",
    "40015": "venue_unavailable", "HTTP 429": "venue_rate_limited",
}

# The venue code in the native adapter's error text (Rust ``Display``), which carries no JSON.
CODE_IN_ADAPTER_TEXT = re.compile(r"\bBitget API error (\d+):")

# Where the exchange manages its API keys: the page a refused or under-permitted key is fixed on.
# Demo keys are managed from the same account page.
KEY_PAGES = {"live": "https://www.bitget.com/account/newapi"}


async def permission_check(config: Any) -> bool:
    """A unified account that is not switching modes (the adapter trades ``/api/v3`` only); the
    read itself needs the key's UTA read permission, so a key without it fails here by code."""
    from algorover.venues.bitget.account import BITGET_SWITCHING_MODES, read_bitget_account_settings

    settings = await read_bitget_account_settings(config, credential_check.REST_TIMEOUT_SECONDS)
    account_mode = str(settings.get("accountMode") or "")
    if account_mode in BITGET_SWITCHING_MODES:
        raise credential_check.CheckFailure("account_mode_unsupported", f"accountMode={account_mode}",
                           "the account is switching modes; check again in a minute")
    return True
