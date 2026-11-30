"""Aster node configuration: what the account's node is built with."""

from __future__ import annotations

from typing import Any
from algorover_core.trading.protocol import ProtocolError
from algorover.venues import node_blueprint
from algorover_core.trading.accounts import LIVE

# Only the venue's own EXTERNAL bars are booked on the data client; INTERNAL bars belong to Nautilus's
# trade aggregator.
BOOKS_REQUIRED_BAR_TYPES = True
# The account's credentials replace whatever the preset carries under the same names.
CREDENTIALS_OVERRIDE_PRESET = True


def current_aster_identity(mode: str) -> str:
    """Read the main account fingerprint from the account file; used only for the freeze, start
    and recovery checks, and never returns the private key."""
    from algorover.venues.account_environment import load_venue_environment
    from algorover.venues.environment import credential_options
    from algorover.venues.adapters import resolve_adapter
    load_venue_environment("ASTER", mode)
    adapter = resolve_adapter("ASTER")
    return node_blueprint.venue_account_id(credential_options(adapter, mode, adapter.exec_config_path), "ASTER", mode)


def require_aster_identity(expected: list[Any], actual: str) -> None:
    if not expected or any(value != actual for value in expected):
        raise ProtocolError("venue_account_mismatch", "Aster main account changed; prepare again",
                            {"cause": "aster_account_identity_mismatch"})


def check_available(mode: str) -> None:
    if mode != LIVE:
        raise ProtocolError("venue_capability_insufficient", "Aster demo is unavailable",
                            {"venue": "ASTER", "mode": mode, "capability": "demo_environment"})


def account_id(credentials: dict[str, Any], mode: str) -> str:
    import hashlib

    from nautilus_trader.adapters.aster.http import normalize_address

    if mode != LIVE:
        raise ProtocolError("venue_capability_insufficient", "Aster demo is unavailable")
    address = normalize_address(credentials.get("account_address", ""))
    return hashlib.sha256(f"ASTER:live:{address}".encode("ascii")).hexdigest()


def check_credentials(credentials: dict[str, Any], mode: str, venue_record: dict[str, Any],
                      data_options: dict[str, Any], expected_accounts: list[Any] | None) -> dict[str, Any]:
    if expected_accounts is not None:
        require_aster_identity(expected_accounts, account_id(credentials, mode))
    # Account credentials and environment are managed by the Runtime; ASTER leverage follows the exchange account.
    if str(venue_record.get("oms_type") or "NETTING").upper() != "NETTING":
        raise ProtocolError("venue_capability_insufficient", "Aster requires NETTING")
    for name in ("account_address", "private_key", "futures_leverages"):
        data_options.pop(name, None)
    return credentials
