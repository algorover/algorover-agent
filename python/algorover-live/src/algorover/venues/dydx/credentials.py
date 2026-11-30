"""dYdX steps of the credential check: error codes, permissions and the private stream login."""

from __future__ import annotations

import re
from typing import Any
from algorover.venues import credential_check

# The currency the account settles in: without it a strategy has no capital there.
SETTLEMENT_CURRENCY = "USDC"

# The permission step checks more than the key's permissions here.
PERMISSION_STEP_NAME = "account_ownership"

# The Indexer balance read does not verify the trading signature, authorization or order permissions.
BALANCE_READ_IS_PARTIAL = True
# The Indexer returns 404 with this text for an address that was never funded; the usual cause is entering
# the API key wallet address or a wrong subaccount number.
ACCOUNT_EMPTY_TEXT = "No subaccount found"

# How the Dashboard names a step of this venue's check where it differs from the step's own name.
STEP_LABELS = {"rest": "publicRest"}


def signer_address(config: Any) -> str:
    """The wallet address the configured private key signs for (offline; the address is public)."""
    from nautilus_trader.core import nautilus_pyo3 as native

    try:
        return native.DydxWallet.from_private_key(config.private_key).address()
    except Exception:  # noqa: BLE001 - never echo the key or the native error text
        raise credential_check.CheckFailure("credentials_invalid", None, "Invalid dYdX private key") from None


async def permission_check(config: Any) -> bool:
    """Read-only check of the main wallet key or the on-chain delegated authenticators; it does
    not sign, place or cancel orders, or change on-chain authorization."""
    from nautilus_trader.core import nautilus_pyo3 as native

    if signer_address(config) == config.wallet_address:
        # The main wallet signing for itself needs no delegated authenticator; the public account
        # read has already been done before this point.
        return True
    try:
        if config.proxy_url:
            # Native gRPC does not support the account proxy; use the read-only on-chain REST of
            # the same network, and never fall back to a direct connection after a failure.
            from algorover.venues.dydx.authorization import read_authorization

            problem = await read_authorization(config, signer_address(config), credential_check.REST_TIMEOUT_SECONDS)
            if problem:
                raise credential_check.CheckFailure(problem, detail="dYdX main wallet authorization did not match the signing key")
            return True
        network = config.environment or native.DydxNetwork.MAINNET
        urls = config.base_url_grpc or native.get_dydx_grpc_urls(network)
        grpc = await native.DydxGrpcClient.connect_with_fallback([urls] if isinstance(urls, str) else urls)
        http = native.DydxHttpClient(network=network, base_url=config.base_url_http,
                                     proxy_url=config.proxy_url)
        # Reuse the execution side's resolver; the authenticator IDs are kept only inside this
        # check's object, and no execution client is started.
        submitter = native.DydxOrderSubmitter(
            grpc_client=grpc, http_client=http, private_key=config.private_key,
            wallet_address=config.wallet_address, subaccount_number=config.subaccount,
            chain_id="dydx-testnet-4" if network == native.DydxNetwork.TESTNET else "dydx-mainnet-1",
            grpc_rate_limit_per_second=config.grpc_rate_limit_per_second,
        )
        await submitter.resolve_authenticators()
    except credential_check.CheckFailure:
        raise
    except Exception as error:  # noqa: BLE001 - the native boundary does not pass through error text that may contain credentials or node URLs
        # The current wheel turns every Rust error into RuntimeError; only the native resolver's
        # explicit rejection prefixes are recognized.
        message = str(error)
        if message.startswith("Configuration error: No authenticators found for "):
            raise credential_check.CheckFailure("permission_missing", detail="No dYdX authenticators for the main wallet") from None
        if message.startswith("Configuration error: No authenticator matches the API wallet's public key."):
            raise credential_check.CheckFailure("account_key_mismatch", detail="No dYdX authenticator matches the signing key") from None
        # The gRPC status comes from the fixed native Display format; a transport failure must not
        # be mistaken for an unauthorized key.
        # The resolver wraps a failed query in Internal, so take the innermost gRPC status that is
        # still preserved.
        statuses = re.findall(r"\bstatus: (\w+),", message) if message.startswith("gRPC error:") else []
        grpc_codes = {"Unavailable": "network_unreachable", "DeadlineExceeded": "network_unreachable",
                      "ResourceExhausted": "venue_rate_limited"}
        code = grpc_codes.get(statuses[-1], "unknown_error") if statuses else credential_check.classify("DYDX", error).code
        raise credential_check.CheckFailure(code, detail="dYdX authorization query failed; retry the credential test") from None
    # The native connections are held by this check's local objects and released when the check
    # subprocess exits; the outer layer applies one wait limit.
    return True


def partial_check_usable(check: dict[str, Any]) -> bool:
    """Accept a dYdX partial check only with full read and authorization evidence; old results cannot bypass the authorization check."""
    if check.get("result") != "partial":
        return False
    steps = check.get("steps")
    if not isinstance(steps, list) or not all(isinstance(step, dict) for step in steps):
        return False
    if any(step.get("status") == "failed" for step in steps):
        return False
    # Each required step must appear exactly once and pass, so conflicting or missing evidence is never taken as a usable credential.
    return all([step.get("status") for step in steps if step.get("step") == name] == ["passed"]
               for name in ("fields", "signer", "rest", "account_ownership"))


def exec_config(adapter: Any, mode: str) -> Any:
    """The read-only credential check is decoupled from the trading blueprint gate, so account reads are
    not blocked because testnet reconciliation has not been accepted yet."""
    from algorover.venues.adapters import instantiate_config
    from algorover.venues.dydx.profile import dydx_account_credentials
    from algorover.venues.environment import adapter_environment, apply_proxy_url, credential_options, credential_requirements

    if adapter.exec_config_path is None:
        raise credential_check.CheckFailure("venue_unsupported", None, "dYdX read-only adapter is unavailable")
    missing = [item["field"] for item in credential_requirements(adapter, mode)
               if item["required"] and not item["configured"]]
    if missing:
        raise credential_check.CheckFailure("credentials_missing", None, ", ".join(missing))
    try:
        options = dydx_account_credentials(credential_options(adapter, mode, adapter.exec_config_path))
        options["environment"] = adapter_environment(adapter.name, mode)
        apply_proxy_url(options, adapter.exec_config_path)
        return instantiate_config(adapter.exec_config_path, options)
    except ValueError:
        raise credential_check.CheckFailure("credentials_missing", None, "Invalid dYdX credentials or configuration") from None
