"""Prepare-time credential preflight: the saved API key must pass the credential check before a
deployment is frozen, so a refused or under-permitted key is reported in the deploy dialog (with
the credentials page one click away) instead of as a connection failure the node retries.

A passing check of the same saved values made within ``REUSE_SECONDS`` is reused (the Dashboard's
"save and test" usually just ran one); a failed or older one is not: the check runs again, so a
permission the user has just granted at the exchange counts. Results that say nothing about the
key (the network, the venue being down or rate limiting) do not refuse: the node's own connect
handles those with its retries.
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Callable

from algorover_core.runtime_operations import OwnerFailure
from algorover_core.trading.protocol import ProtocolError
from algorover.venues.registry import venue_hook

LOGGER = logging.getLogger("algorover.trading.prepare")

REUSE_SECONDS = 600.0
# Check results that are not about the saved key: the connect retries them, prepare does not refuse.
TRANSIENT_RESULTS = frozenset({"network_unreachable", "venue_rate_limited", "venue_unavailable",
                               "venue_unsupported", "unknown_error"})

CredentialChecker = Callable[[str, str], "dict[str, Any] | None"]


def _verified_partial(venue: str, check: dict[str, Any]) -> bool:
    """Whether the venue accepts this check although it is only partial (``credentials.partial_check_usable``)."""
    rule = venue_hook(venue.upper(), "credentials", "partial_check_usable")
    return rule is not None and rule(check)


def credential_check(venue: str, mode: str) -> dict[str, Any] | None:
    """A recent passing check of the saved values, or a fresh check; None when none could be run."""
    from algorover.platform.paths import state_root
    from algorover.venues.credential_store import remember_check, saved_fingerprint, stored_check
    from algorover.inspection import Inspection
    from algorover.venues.adapters import resolve_adapter
    from algorover.venues.environment import credential_requirements

    variables = [item["environment_variable"] for item in credential_requirements(resolve_adapter(venue), mode)]
    recent = stored_check(venue, mode, variables)
    # A venue with a partial-check rule never reuses a plain "ok": only its own evidence counts.
    plain_ok = venue_hook(venue.upper(), "credentials", "partial_check_usable") is None
    if recent is not None and ((recent.get("result") == "ok" and plain_ok)
                               or _verified_partial(venue, recent)) and _fresh(recent.get("checked_at")):
        return recent
    fingerprint = saved_fingerprint(variables)
    try:
        result = Inspection(state_root(), "prepare").check_credentials(venue, mode, {})
    except OwnerFailure as error:
        # Our own tooling failed, not the key: the deployment goes on to the node's connect.
        LOGGER.warning("credential preflight could not run: %s", error.code,
                       extra={"event": "trading.prepare.credential_preflight_unavailable", "params": {"venue": venue, "mode": mode}})
        return None
    remember_check(venue, mode, result, fingerprint=fingerprint)
    return result


def refuse_if_failed(venue: str, mode: str, check: dict[str, Any]) -> None:
    """Raise ``credential_check_failed`` when ``check`` says the saved key cannot trade here."""
    result = check.get("result")
    if (not isinstance(result, str) or result == "ok" or result in TRANSIENT_RESULTS
            or _verified_partial(venue, check)):
        return
    failed = next((step for step in check.get("steps") or []
                   if isinstance(step, dict) and step.get("status") == "failed"), {})
    parameters: dict[str, Any] = {"venue": venue, "mode": mode, "result": result,
                                  "missing": [str(item) for item in failed.get("missing") or []]}
    for key in ("step", "venue_code", "venue_message"):
        value = failed.get(key)
        if isinstance(value, str) and value:
            parameters[key] = value
    if isinstance(check.get("checked_at"), str):
        parameters["checked_at"] = check["checked_at"]
    raise ProtocolError("credential_check_failed", f"the saved credentials failed their check: {result}", parameters)


def _fresh(checked_at: Any) -> bool:
    if not isinstance(checked_at, str):
        return False
    try:
        moment = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return 0 <= (datetime.now(timezone.utc) - moment).total_seconds() <= REUSE_SECONDS
