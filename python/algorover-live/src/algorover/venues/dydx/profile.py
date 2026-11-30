"""dydx: moved from algorover.venues.environment."""

from __future__ import annotations

import re
from typing import Any
from algorover.venues import environment

# The adapter's own names for the demo and production environments (``environment.adapter_environment``).
DEMO_ENVIRONMENT = "TESTNET"
LIVE_ENVIRONMENT = "MAINNET"

# Besides the signing key, a dYdX account is named by its main wallet address and subaccount. A private
# key may belong to an API key wallet, so the main wallet address cannot be derived from it and the user
# must enter it; the subaccount defaults to 0.
EXTRA_CREDENTIAL_FIELDS = ("wallet_address", "subaccount")
OPTIONAL_CREDENTIAL_FIELDS = ("subaccount",)


def _valid_dydx_address(address: Any) -> bool:
    """Validate the Bech32 encoding and checksum of a dYdX account address."""
    alphabet = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
    if not isinstance(address, str) or not re.fullmatch(r"dydx1[023456789acdefghjklmnpqrstuvwxyz]{38}", address):
        return False
    # Cosmos addresses use the original Bech32 checksum (constant 1), not Bech32m.
    hrp = "dydx"
    values = [ord(char) >> 5 for char in hrp] + [0] + [ord(char) & 31 for char in hrp]
    values += [alphabet.index(char) for char in address[5:]]
    checksum = 1
    for value in values:
        upper = checksum >> 25
        checksum = ((checksum & 0x1FFFFFF) << 5) ^ value
        for index, generator in enumerate((0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)):
            if (upper >> index) & 1:
                checksum ^= generator
    return checksum == 1


def dydx_account_credentials(credentials: dict[str, Any]) -> dict[str, Any]:
    """Determine the dYdX main wallet and subaccount; delegated-signing authorization is verified
    online by the native client."""
    result = dict(credentials)
    # Authenticators cannot be specified by hand to skip the native on-chain auto-discovery.
    if result.get("authenticator_ids"):
        raise ValueError("dYdX delegated signers are not supported")
    try:
        from nautilus_trader.core import nautilus_pyo3 as native

        native.DydxWallet.from_private_key(result["private_key"])
    except Exception:
        raise ValueError("Invalid dYdX private key") from None
    # The private key may derive an API key wallet while the funds sit in the main wallet, so the
    # derived address is no longer used as a fallback.
    address = result.get("wallet_address")
    if not address:
        raise ValueError("dYdX wallet address is required")
    if not _valid_dydx_address(address):
        raise ValueError("Invalid dYdX wallet address")
    # A different address means delegated signing; when the execution client connects, the native
    # client reads the on-chain authenticators (read-only) and matches the signing public key.
    subaccount = result.get("subaccount", 0)
    if isinstance(subaccount, bool) or not isinstance(subaccount, int) or not 0 <= subaccount <= 127:
        raise ValueError("subaccount must be between 0 and 127")
    result.update(wallet_address=address, subaccount=subaccount)
    return result


def apply_mode_constraints(mode: str, options: dict[str, Any]) -> None:
    """Apply the fields the trading mode owns and reject a preset that overrides them."""
    # The platform mode owns the trading network and the credentials; a preset cannot route
    # testnet requests to mainnet.
    expected = environment.adapter_environment("DYDX", mode)
    configured = options.get("environment")
    if configured is not None and str(getattr(configured, "name", configured)).split(".")[-1].upper() != expected:
        raise ValueError(f"dYdX {mode} requires environment={expected}")
    forbidden = {"wallet_address", "private_key", "subaccount", "authenticator_ids"}
    if any(key.lower() in forbidden or "url" in key.lower() or "endpoint" in key.lower() for key in options):
        raise ValueError("dYdX forbids endpoint or credential overrides in adapter options")
    options["environment"] = expected


def parse_credential(field: str, value: str, label: str) -> Any:
    """The saved text of ``field`` as the native config takes it."""
    if field != "subaccount":
        return value
    text = value.strip()
    if re.fullmatch(r"[0-9]+", text) is None or not 0 <= int(text) <= 127:
        raise ValueError("subaccount must be between 0 and 127")
    return int(text)
