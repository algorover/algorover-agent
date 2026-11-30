"""dYdX node configuration: what the account's node is built with."""

from __future__ import annotations

from typing import Any
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.accounts import MODES

# The data client takes the execution client's checked credentials (those its config accepts).
DATA_CLIENT_USES_EXEC_CREDENTIALS = True


def dydx_public_identity(credentials: dict[str, Any], mode: str) -> dict[str, Any]:
    """Return only the main wallet, the subaccount and the derived public signer address; the private key is not kept."""
    from algorover.venues.dydx.profile import dydx_account_credentials

    try:
        account = dydx_account_credentials(credentials)
    except ValueError as error:
        raise ProtocolError("credentials_missing", str(error), {"venue": "DYDX", "mode": mode}) from None
    return _dydx_identity_from_verified(account)


def _dydx_identity_from_verified(account: dict[str, Any]) -> dict[str, Any]:
    """Project verified credentials into a confirmable public identity; the signer address does
    not enter the client configuration."""
    from nautilus_trader.core import nautilus_pyo3 as native

    signer = native.DydxWallet.from_private_key(account["private_key"]).address()
    return {"wallet_address": account["wallet_address"], "subaccount": account["subaccount"],
            "signer_address": signer}


def current_dydx_identity(mode: str) -> dict[str, Any]:
    """Reload the account credentials, for prepare to freeze and for start to re-check."""
    from algorover.venues.adapters import resolve_adapter
    from algorover.venues.account_environment import load_venue_environment
    from algorover.venues.environment import credential_options

    load_venue_environment("DYDX", mode)
    adapter = resolve_adapter("DYDX")
    try:
        credentials = credential_options(adapter, mode, adapter.exec_config_path)
    except ValueError as error:
        raise ProtocolError("credentials_missing", str(error), {"venue": "DYDX", "mode": mode}) from None
    return dydx_public_identity(credentials, mode)


def require_dydx_identity(expected: Any, actual: dict[str, Any]) -> None:
    """An old intent, an old instance or a changed account must each be prepared and confirmed again."""
    if (not isinstance(expected, dict) or not isinstance(expected.get("wallet_address"), str)
            or not isinstance(expected.get("signer_address"), str)
            or type(expected.get("subaccount")) is not int or expected != actual):
        raise ProtocolError("venue_account_mismatch", "dYdX account changed or was not confirmed; prepare again",
                            {"cause": "dydx_account_identity_mismatch"})


def checked_dydx_credentials(credentials: dict[str, Any], mode: str, expected_accounts: list[Any] | None) -> dict[str, Any]:
    """Check the credentials the node will actually use; return an in-memory copy that includes the raw private key."""
    from algorover.venues.dydx.profile import dydx_account_credentials

    try:
        verified = dydx_account_credentials(credentials)
    except ValueError as error:
        raise ProtocolError("credentials_missing", str(error), {"venue": "DYDX", "mode": mode}) from None
    identity = _dydx_identity_from_verified(verified)
    if not expected_accounts:
        raise ProtocolError("venue_account_mismatch", "dYdX account was not confirmed; prepare again",
                            {"cause": "dydx_account_identity_mismatch"})
    for expected in expected_accounts:
        require_dydx_identity(expected, identity)
    return verified


def check_available(mode: str) -> None:
    """Allow only explicit trading modes, so an unknown value cannot land on mainnet through the
    adapter's default configuration."""
    if mode not in MODES:
        raise ProtocolError("venue_capability_insufficient", "dYdX requires demo or live mode",
                            {"venue": "DYDX", "mode": mode, "capability": "trading_validation"})


def account_id(credentials: dict[str, Any], mode: str) -> str:
    """The main wallet and subaccount together define the account identity. The main wallet is
    format-checked; delegated-signing authorization must be verified by the on-chain authenticators."""
    import hashlib

    from algorover.venues.dydx.profile import dydx_account_credentials

    try:
        account = dydx_account_credentials(credentials)
    except ValueError as error:
        raise ProtocolError("credentials_missing", str(error), {"venue": "DYDX", "mode": mode}) from None
    identity = f'{account["wallet_address"]}:{account["subaccount"]}'
    return hashlib.sha256(identity.encode("ascii")).hexdigest()


def check_credentials(credentials: dict[str, Any], mode: str, venue_record: dict[str, Any],
                      data_options: dict[str, Any], expected_accounts: list[Any] | None) -> dict[str, Any]:
    """The checked credentials both clients use, so the account cannot switch between two reads."""
    return checked_dydx_credentials(credentials, mode, expected_accounts)
