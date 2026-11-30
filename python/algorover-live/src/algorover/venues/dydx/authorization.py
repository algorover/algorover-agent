"""Read the dYdX on-chain authenticators through the account proxy; only the signing public key
is checked, and no private key, signature or transaction is sent.

GetAuthenticators on the Cosmos LCD is the HTTP mapping of the native gRPC query.
Only the composite authenticator public-key match structure the execution side supports is
recognized; a match does not claim that the subaccount or order permissions have passed.
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any
from urllib.parse import quote

from algorover.venues.account_readers import AccountSnapshotError

# Matches the on-chain REST network mapping in the custom adapter's common/consts.rs; these are
# not Indexer addresses.
_REST_URLS = {"testnet": "https://test-dydx-rest.kingnodes.com",
              "mainnet": "https://dydx-ops-rest.kingnodes.com"}
_BECH32_ALPHABET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _matches_signer(public_key: bytes, signer: str) -> bool:
    """Cosmos compressed public key -> RIPEMD160(SHA256); compared with the 32-character data part
    of the address the native client already derived."""
    if len(public_key) != 33 or public_key[0] not in (2, 3):
        raise ValueError("Invalid compressed public key")
    digest = hashlib.new("ripemd160", hashlib.sha256(public_key).digest()).digest()
    value = int.from_bytes(digest, "big")
    # 160 bits split exactly into 32 five-bit characters, so no padding is needed; the checksum is
    # already guaranteed by the native address derivation.
    payload = "".join(_BECH32_ALPHABET[(value >> shift) & 31] for shift in range(155, -1, -5))
    return signer.startswith("dydx1") and len(signer) == 43 and signer[5:-6] == payload


def _judge(payload: Any, signer: str) -> str | None:
    """Return None for a match, otherwise a check result code; an unknown format must not be read
    as missing authorization."""
    rows = payload.get("account_authenticators") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise AccountSnapshotError("invalid_response")
    if not rows:
        return "permission_missing"
    unknown = False
    for row in rows:
        try:
            # Protobuf bytes are base64 in the LCD; the content is the JSON array of the composite
            # authenticator's children.
            children = json.loads(base64.b64decode(row["config"], validate=True))
            if not isinstance(children, list) or not children:
                raise ValueError("Unsupported authenticator config")
            if not all(isinstance(child, dict) and isinstance(child.get("type"), str)
                       and isinstance(child.get("config"), str) for child in children):
                raise ValueError("Invalid sub-authenticator")
            for child in children:
                if child["type"] == "SignatureVerification" and _matches_signer(
                        base64.b64decode(child["config"], validate=True), signer):
                    return None
        except (ValueError, TypeError, KeyError):
            unknown = True
    if unknown:
        raise AccountSnapshotError("invalid_response")
    return "account_key_mismatch"


async def read_authorization(config: Any, signer: str, timeout_seconds: int) -> str | None:
    """Query the selected network through the explicit account proxy; a failure does not fall back
    to gRPC or a direct connection."""
    from nautilus_trader.core import nautilus_pyo3 as native

    network = "testnet" if config.environment == native.DydxNetwork.TESTNET else "mainnet"
    url = _REST_URLS[network] + "/dydxprotocol/accountplus/authenticators/" + quote(config.wallet_address, safe="")
    client = native.HttpClient(default_headers={"User-Agent": "AlgoRover"},
                               timeout_secs=timeout_seconds, proxy_url=config.proxy_url)
    response = await client.get(url, timeout_secs=timeout_seconds)
    if response.status != 200:
        # An HTTP error body is not a verdict on the credentials, and the proxy address or
        # credentials are not passed through.
        raise AccountSnapshotError("query_failed", venue_code=f"HTTP {response.status}")
    try:
        payload = json.loads(bytes(response.body))
    except ValueError:
        raise AccountSnapshotError("invalid_response") from None
    return _judge(payload, signer)
