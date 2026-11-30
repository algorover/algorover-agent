"""Bybit steps of the credential check: error codes, permissions and the private stream login."""

from __future__ import annotations

import re
from typing import Any
from algorover.venues import credential_check


# Bybit V5 error codes (HTTP 200 with retCode; the native client raises "Bybit error <code>: <msg>").
CODES = {
    "10003": "authentication_failed", "10004": "authentication_failed", "10007": "authentication_failed",
    "33004": "authentication_failed",   # the key has expired
    "10005": "permission_missing",      # "Permission denied": which one, query-api tells
    "10010": "ip_not_allowed",
    "10002": "timestamp_rejected",      # request time outside the receive window: clock or latency
    "10009": "region_restricted", "HTTP 403": "region_restricted",
    "10006": "venue_rate_limited", "10018": "venue_rate_limited", "HTTP 429": "venue_rate_limited",
    "10016": "venue_unavailable",
}

# The venue code in the native adapter's error text (Rust ``Display``), which carries no JSON.
CODE_IN_ADAPTER_TEXT = re.compile(r"\bBybit (?:API )?error (-?\d+):")

# Why the permission step is skipped when the exchange has no such read for the key's environment.
UNCHECKED_PERMISSION_CODE = "environment_not_covered"

# Where the exchange manages its API keys: the page a refused or under-permitted key is fixed on.
# Demo keys are managed from the same account page.
KEY_PAGES = {"live": "https://www.bybit.com/app/user/api-management"}


async def permission_check(config: Any) -> bool | str:
    """Not read-only, and contract trade granted (False: demo/testnet key, no such read here).

    Bybit's API management offers the futures permission under two names: "Contract" (orders
    and positions, ``ContractTrade``) and "Unified Trading"/"Derivatives" (``DerivativesTrade``);
    either lets the unified account trade linear perpetuals.
    """
    from algorover.venues.bybit.account import read_bybit_api_key

    key = await read_bybit_api_key(config, credential_check.REST_TIMEOUT_SECONDS)
    if key is None:
        return False
    if str(key.get("readOnly")) == "1":
        raise credential_check.CheckFailure("permission_missing", "readOnly=1", "read-only key", ["trade"])
    permissions = key.get("permissions") if isinstance(key.get("permissions"), dict) else {}
    contract = set(permissions.get("ContractTrade") or [])
    derivatives = set(permissions.get("Derivatives") or [])
    if not ({"Order", "Position"} <= contract or "DerivativesTrade" in derivatives):
        raise credential_check.CheckFailure("permission_missing", "permissions",
                           f"ContractTrade={','.join(sorted(contract)) or 'none'}, "
                           f"Derivatives={','.join(sorted(derivatives)) or 'none'}", ["futures"])
    return credential_check.WITHDRAWAL_ENABLED if "Withdraw" in (permissions.get("Wallet") or []) else True
