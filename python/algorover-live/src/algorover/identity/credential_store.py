"""Failures of the Live credential file (``<state>/auth/credentials.json``, ADR 0037)."""

from __future__ import annotations

from algorover.identity.errors import AuthError


def credential_store_error(stage: str, exc: BaseException | None = None) -> AuthError:
    diagnostics: dict[str, int | str] = {}
    if exc is not None:
        diagnostics["error_type"] = type(exc).__name__
        returncode = getattr(exc, "returncode", None)
        winerror = getattr(exc, "winerror", None)
        if isinstance(returncode, int):
            diagnostics["returncode"] = returncode
        if isinstance(winerror, int):
            diagnostics["winerror"] = winerror
    return AuthError("CREDENTIAL_STORE_ERROR", stage=stage, diagnostics=diagnostics)
