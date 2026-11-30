"""Lighter node client options."""

from __future__ import annotations
from typing import Any
from algorover_core.trading.protocol import ProtocolError

# The account's credentials replace whatever the preset carries under the same names.
CREDENTIALS_OVERRIDE_PRESET = True
# Starting the node submits no integrator approval and attaches no third-party order attribution.
FORCED_EXEC_OPTIONS = {"integrator_attribution": False, "submit_integrator_approval": False}


def restrict_data_options(data_options: dict[str, Any], venue_record: dict[str, Any]) -> None:
    # The account environment owns the credentials; overrides from the strategy are not
    # accepted and another account's cache is not shared.
    for name in ("private_key", "account_index", "api_key_index", "integrator_attribution",
                 "submit_integrator_approval"):
        data_options.pop(name, None)
    if str(venue_record.get("oms_type") or "NETTING").upper() != "NETTING":
        raise ProtocolError("venue_capability_insufficient", "Lighter requires NETTING")


def account_id(credentials: dict[str, Any], mode: str) -> str:
    """Lighter identifies an account by environment and account index. Rotating the key does not change
    the account; the same index on mainnet and testnet is still two different accounts."""
    from algorover_core.trading.accounts import key_fingerprint

    index = credentials.get("account_index")
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index <= 2**48 - 2:
        raise ProtocolError("credentials_missing", "", {"venue": "LIGHTER", "mode": mode})
    return key_fingerprint(f"LIGHTER:{mode.lower()}:{index}")
