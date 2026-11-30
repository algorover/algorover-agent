"""Whether a Hyperliquid private key acts on the account its address reads.

The two are independent. ``account_address`` selects what REST reads and stream subscriptions
look at; an exchange request carries only the signature (and a vault address, which AlgoRover
does not configure), so the signer decides which account trades. An agent (API) wallet's own
address reads as an empty account (the exchange's docs name this as a common mistake), and an
address the key has no authority over reads one account while orders land on another.

``userRole`` is a public read, so this proves authority without ordering. It costs weight 60 of
the exchange's limit, so it runs for a credential check and once per node start, never per
reconciliation cycle. An authorised agent can still lapse later (the exchange prunes expired
wallets), so a pass holds for the moment it was read.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
from typing import Any

from algorover.venues.account_readers import AccountSnapshotError
from algorover.venues import account_readers

INFO_TIMEOUT_SECONDS = 5
_INFO_URLS = {"testnet": "https://api.hyperliquid-testnet.xyz/info", "mainnet": "https://api.hyperliquid.xyz/info"}
_USER_AGENT = "AlgoRover"

# ``userAbstraction`` answers that share one balance per asset between spot and perpetuals.
UNIFIED_MODES = frozenset({"unifiedAccount", "portfolioMargin"})

ADDRESS_IS_AGENT = "account_address_is_agent"
KEY_MISMATCH = "account_key_mismatch"
TYPE_UNSUPPORTED = "account_type_unsupported"
OWNERSHIP_REASONS = frozenset({ADDRESS_IS_AGENT, KEY_MISMATCH, TYPE_UNSUPPORTED})


@dataclass(frozen=True)
class OwnershipProblem:
    """Why the address and the key do not name one tradable account."""

    code: str
    role: str
    # The account the role links to, masked: enough to recognise, not to paste into a log.
    account: str | None = None


def mask_address(address: str | None) -> str | None:
    return f"{address[:6]}…{address[-4:]}" if address and len(address) > 12 else address


def judge_ownership(address: str, address_role: tuple[str, str | None], signer: str,
                    signer_role: tuple[str, str | None] | None) -> OwnershipProblem | None:
    """The verdict on one address and one signer; ``signer_role`` is None when the two are equal."""
    role, linked = address_role
    if role == "agent":
        return OwnershipProblem(ADDRESS_IS_AGENT, role, mask_address(linked))
    if role in {"vault", "subAccount"}:
        # Trading one of these needs a vault address on every request, which AlgoRover does not send.
        return OwnershipProblem(TYPE_UNSUPPORTED, role, mask_address(linked))
    if role not in {"user", "missing"}:
        return None  # a role this code does not know says nothing about authority
    if address.lower() == signer.lower() or signer_role is None:
        return None
    signer_kind, signer_user = signer_role
    if signer_kind == "agent" and (signer_user or "").lower() == address.lower():
        return None
    if role == "missing" and signer_kind == "missing":
        return None  # neither exists on this network: the check's empty-account warning names that
    return OwnershipProblem(KEY_MISMATCH, role, mask_address(signer_user) if signer_kind == "agent" else None)


async def read_ownership(config: Any) -> OwnershipProblem | None:
    """Read both roles and judge them; no address configured means the adapter derives it from the key."""
    address = getattr(config, "account_address", None)
    if not address:
        return None
    address_role = await _read_role(config, address)
    if address_role[0] not in {"user", "missing"}:
        return judge_ownership(address, address_role, address, None)
    signer = signer_address(config)
    signer_role = None if signer.lower() == address.lower() else await _read_role(config, signer)
    return judge_ownership(address, address_role, signer, signer_role)


async def read_abstraction(config: Any) -> str:
    """The account's abstraction mode as the exchange names it (``userAbstraction``, a public read).

    ``unifiedAccount`` and ``portfolioMargin`` share one balance per asset between spot and
    perpetuals, and the exchange's docs say their balances and holds show in the spot
    clearinghouse state while the perpetual state is "not meaningful". ``disabled``, ``default``
    and the discontinued ``dexAbstraction`` keep separate spot and perpetual balances.
    """
    mode = await _info(config, {"type": "userAbstraction", "user": config.account_address})
    if not isinstance(mode, str) or not mode:
        raise AccountSnapshotError("invalid_response")
    return mode


async def holds_perp_funds(config: Any) -> bool:
    """Whether the perpetual account itself holds value (the combined read also counts spot USDC).

    Only meaningful for a standard-mode account (``read_abstraction``): a unified account reports
    zero here while its shared balance sits in the spot clearinghouse state.
    """
    state = await _info(config, {"type": "clearinghouseState", "user": config.account_address})
    if not isinstance(state, dict):
        raise AccountSnapshotError("invalid_response")
    summary = state.get("marginSummary")
    values = (summary.get("accountValue") if isinstance(summary, dict) else None, state.get("withdrawable"))
    try:
        return any(Decimal(str(value)) > 0 for value in values if value is not None)
    except InvalidOperation as error:
        raise AccountSnapshotError("invalid_response") from error


async def unified_free_funds(config: Any, currency: str) -> Decimal:
    """What a unified account can still commit in ``currency``: spot ``total`` less ``hold``.

    The spot clearinghouse state is the exchange's named source of truth for a unified account's
    trading balance; ``hold`` is what open orders and positions already occupy.
    """
    state = await _info(config, {"type": "spotClearinghouseState", "user": config.account_address})
    balances = state.get("balances") if isinstance(state, dict) else None
    if not isinstance(balances, list):
        raise AccountSnapshotError("invalid_response")
    free = Decimal(0)
    try:
        for balance in balances:
            if isinstance(balance, dict) and balance.get("coin") == currency:
                free += Decimal(str(balance.get("total", "0"))) - Decimal(str(balance.get("hold", "0")))
    except InvalidOperation as error:
        raise AccountSnapshotError("invalid_response") from error
    return free


# How long an account's abstraction mode is trusted before it is asked again: the mode decides whether the
# perpetual state means anything, and it changes only when the user switches it at the exchange.
ABSTRACTION_TTL_SECONDS = 600.0
_abstraction_cache: dict[tuple[bool, str], tuple[float, str]] = {}


async def read_perp_valuation(config: Any, address: str) -> tuple[str, str | None] | None:
    """The exchange's own account value of the perpetual account (``marginSummary.accountValue``: collateral
    plus unrealized P&L) and the summed unrealized P&L of its positions.

    None when the perpetual state does not describe the account's USDC: a unified or portfolio-margin
    account (its balance is the spot state, see ``read_abstraction``), or a perpetual account holding
    nothing while the funds sit in spot. The adapter's account state reports ``totalRawUsd`` as the
    balance, which leaves out the value of open positions, so equity is read here.
    """
    import time

    from nautilus_trader.core import nautilus_pyo3 as native

    key = (_environment(config) == native.HyperliquidEnvironment.TESTNET, address.lower())
    cached = _abstraction_cache.get(key)
    now = time.monotonic()
    if cached is None or now - cached[0] > ABSTRACTION_TTL_SECONDS:
        mode = await _info(config, {"type": "userAbstraction", "user": address})
        if not isinstance(mode, str) or not mode:
            raise AccountSnapshotError("invalid_response")
        cached = _abstraction_cache[key] = (now, mode)
    if cached[1] in UNIFIED_MODES:
        return None
    state = await _info(config, {"type": "clearinghouseState", "user": address})
    summary = state.get("marginSummary") if isinstance(state, dict) else None
    if not isinstance(summary, dict):
        raise AccountSnapshotError("invalid_response")
    try:
        value = Decimal(str(summary["accountValue"]))
        holds = any(Decimal(str(amount)) != 0 for amount in (
            summary.get("totalRawUsd"), summary.get("totalMarginUsed"), state.get("withdrawable")) if amount is not None)
        positions = state.get("assetPositions")
        pnl = None if not isinstance(positions, list) else sum(
            (Decimal(str(item["position"]["unrealizedPnl"])) for item in positions), Decimal(0))
    except (KeyError, TypeError, InvalidOperation) as error:
        raise AccountSnapshotError("invalid_response") from error
    if not holds or not value.is_finite() or (pnl is not None and not pnl.is_finite()):
        return None
    return str(value), None if pnl is None else str(pnl)


def signer_address(config: Any) -> str:
    """The address of the configured private key, derived locally by the adapter."""
    from nautilus_trader.adapters.hyperliquid.factories import get_cached_hyperliquid_http_client

    # Bypass only the constructor's cache: the execution client must not share this client. It sends nothing.
    return get_cached_hyperliquid_http_client.__wrapped__(
        private_key=config.private_key, environment=_environment(config), proxy_url=config.proxy_url,
    ).get_user_address()


def _environment(config: Any) -> Any:
    from nautilus_trader.core import nautilus_pyo3 as native

    return config.environment or native.HyperliquidEnvironment.MAINNET


async def _read_role(config: Any, address: str) -> tuple[str, str | None]:
    payload = await _info(config, {"type": "userRole", "user": address})
    role = payload.get("role") if isinstance(payload, dict) else None
    if not isinstance(role, str):
        raise AccountSnapshotError("invalid_response")
    data = payload.get("data")
    linked = (data.get("user") or data.get("master")) if isinstance(data, dict) else None
    return role, linked if isinstance(linked, str) else None


async def _info(config: Any, body: dict[str, Any]) -> Any:
    from nautilus_trader.core import nautilus_pyo3 as native

    testnet = _environment(config) == native.HyperliquidEnvironment.TESTNET
    http = native.HttpClient(default_headers={"User-Agent": _USER_AGENT}, timeout_secs=INFO_TIMEOUT_SECONDS,
                             proxy_url=config.proxy_url)
    response = await http.post(_INFO_URLS["testnet" if testnet else "mainnet"],
                               headers={"Content-Type": "application/json"}, body=json.dumps(body).encode(),
                               timeout_secs=INFO_TIMEOUT_SECONDS)
    if response.status != 200:
        raise AccountSnapshotError("query_failed", venue_code=f"HTTP {response.status}")
    try:
        return json.loads(bytes(response.body))
    except ValueError as error:
        raise AccountSnapshotError("invalid_response", venue_code=f"HTTP {response.status}") from error


async def _hyperliquid(client: Any) -> list[dict[str, Any]]:
    """The adapter's account state, with the exchange's account value as the USDC equity.

    The valuation is a second, public read that only the page shows. When it fails the rows keep an
    unknown equity: the account read itself succeeded and stays the cycle's health proof."""
    rows = account_readers._native(await client._client.request_account_state())
    address = getattr(client, "_account_address", None)
    if not address:
        return rows
    from algorover.venues.hyperliquid.account import read_perp_valuation

    try:
        valuation = await read_perp_valuation(client._config, address)
    except Exception as error:  # noqa: BLE001 - display only, see above
        account_readers.LOGGER.info("hyperliquid account value read failed: %s", type(error).__name__)
        return rows
    if valuation is not None:
        for row in rows:
            if row["currency"] == "USDC":
                row.update(equity=valuation[0], unrealized_pnl=valuation[1])
    return rows


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    rows = await _hyperliquid(client)
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    from nautilus_trader.core import nautilus_pyo3 as native

    config, timeout_seconds = read.config, read.timeout_seconds
    clients = read.clients
    account_id = read.account_id
    from nautilus_trader.adapters.hyperliquid.factories import get_cached_hyperliquid_http_client
    client = get_cached_hyperliquid_http_client.__wrapped__(
        private_key=config.private_key, vault_address=config.vault_address,
        account_address=config.account_address, timeout_secs=timeout_seconds,
        environment=config.environment or native.HyperliquidEnvironment.MAINNET,
        proxy_url=config.proxy_url, normalize_prices=config.normalize_prices,
    )
    clients.append(client)
    client.set_account_id(str(account_id))
    return account_readers._native(await client.request_account_state())
