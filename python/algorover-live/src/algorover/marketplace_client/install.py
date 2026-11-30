"""Downloading a strategy package and installing it into the local package repository; restoring from the installation history."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from collections.abc import Callable
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request
from algorover.identity import facade as auth
from algorover.platform.config import marketplace_origin
from algorover.packages import listing, repository
from algorover.packages import root as package_root
from algorover.marketplace_client import account as marketplace_account
from algorover.marketplace_client import transport
from algorover.identity import pending_installations as identity_pending_installations


def _quota_period(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict) or set(value) != {"limit", "used", "resets_at"}:
        return None
    limit, used, resets_at = value.get("limit"), value.get("used"), value.get("resets_at")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        return None
    if not isinstance(used, int) or isinstance(used, bool) or not 0 <= used <= limit:
        return None
    if not isinstance(resets_at, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", resets_at):
        return None
    try:
        datetime.fromisoformat(resets_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    return {"limit": limit, "used": used, "resets_at": resets_at}


def _download_request_error(exc: HTTPError) -> transport.MarketplaceRequestError:
    if exc.code == 404:
        exc.close()
        return transport.MarketplaceRequestError("VERSION_UNAVAILABLE", 404, False)
    retry_after = transport._retry_after(exc.headers)
    try:
        raw = exc.read(transport.MAX_ERROR_BYTES + 1)
    finally:
        exc.close()
    if len(raw) > transport.MAX_ERROR_BYTES:
        return transport.MarketplaceRequestError("REMOTE_ERROR", exc.code, exc.code >= 500, retry_after=retry_after)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return transport.MarketplaceRequestError("REMOTE_ERROR", exc.code, exc.code >= 500, retry_after=retry_after)
    error = payload.get("error") if isinstance(payload, dict) else None
    failure = transport._failure_v2(payload)
    request_id = exc.headers.get("X-AlgoRover-Request-Id")
    failure_retry = failure.get("retry") if isinstance(failure, dict) else None
    retry_advised = failure_retry.get("advised") is True if isinstance(failure_retry, dict) else None
    if not isinstance(error, dict) or not isinstance(error.get("code"), str):
        return transport.MarketplaceRequestError("REMOTE_ERROR", exc.code, exc.code >= 500, retry_after=retry_after)
    code = error["code"]
    if code == "DOWNLOAD_QUOTA_EXCEEDED" and exc.code == 429 and retry_after is not None \
            and error.get("retryable") is True:
        scopes = error.get("limiting_scopes")
        quotas = error.get("quotas")
        if isinstance(scopes, list) and scopes and len(scopes) == len(set(scopes)) \
                and all(scope in {"network", "live_user"} for scope in scopes) \
                and isinstance(quotas, dict) and set(quotas) == {"network", "live_user"}:
            parsed_quotas: dict[str, dict[str, dict[str, Any]]] = {}
            for scope in ("network", "live_user"):
                quota = quotas.get(scope)
                if not isinstance(quota, dict) or set(quota) != {"daily", "monthly"}:
                    break
                daily = _quota_period(quota.get("daily"))
                monthly = _quota_period(quota.get("monthly"))
                if daily is None or monthly is None:
                    break
                parsed_quotas[scope] = {"daily": daily, "monthly": monthly}
            exhausted = {scope for scope, quota in parsed_quotas.items()
                         if quota["daily"]["used"] >= quota["daily"]["limit"]
                         or quota["monthly"]["used"] >= quota["monthly"]["limit"]}
            if len(parsed_quotas) == 2 and set(scopes) == exhausted:
                return transport.MarketplaceRequestError(code, 429, True if retry_advised is None else retry_advised, retry_after=retry_after,
                                               limiting_scopes=scopes, quotas=parsed_quotas,
                                               failure=failure, request_id=request_id)
        return transport.MarketplaceRequestError("REMOTE_ERROR", 429, False, retry_after=retry_after)
    if code == "DOWNLOAD_QUOTA_UNAVAILABLE":
        if exc.code == 503 and error.get("retryable") is True:
            return transport.MarketplaceRequestError(code, 503, True if retry_advised is None else retry_advised, retry_after=retry_after,
                                           failure=failure, request_id=request_id)
        return transport.MarketplaceRequestError("REMOTE_ERROR", exc.code, exc.code >= 500, retry_after=retry_after)
    allowed = {
        "ENTITLEMENT_REQUIRED": exc.code == 403,
        "RATE_LIMITED": exc.code == 429,
        "AUTH_REQUIRED": exc.code == 401,
        "INVALID_TOKEN": exc.code == 401,
        "INSUFFICIENT_SCOPE": exc.code == 403,
    }
    if allowed.get(code):
        return transport.MarketplaceRequestError(
            code, exc.code, retry_advised if retry_advised is not None else code == "RATE_LIMITED",
            retry_after=retry_after,
            failure=failure,
            request_id=request_id,
        )
    if failure is not None:
        retry = failure.get("retry")
        failure_code = failure.get("code")
        if isinstance(failure_code, str):
            return transport.MarketplaceRequestError(
                failure_code,
                exc.code,
                isinstance(retry, dict) and retry.get("advised") is True,
                retry_after=retry_after,
                failure=failure,
                request_id=request_id,
            )
    return transport.MarketplaceRequestError("REMOTE_ERROR", exc.code, exc.code >= 500, retry_after=retry_after)


def _download(slug: str, version: str, *, metadata: dict[str, str] | None = None,
              on_bytes: Callable[[int, int], None] | None = None) -> bytes:
    """Stream an archive to disk and validate declared and actual integrity."""
    url = f"{marketplace_origin()}/api/live/strategies/{slug}/{version}/download"
    temporary_path: Path | None = None
    try:
        token = auth.access_token()
        for attempt in range(2):
            try:
                response_context = transport.urlopen(Request(url, method="GET", headers={
                    "User-Agent": "AlgoRover Marketplace/1.0", "Authorization": f"Bearer {token}",
                }), timeout=60)
                break
            except HTTPError as exc:
                if exc.code == 401 and attempt == 0:
                    try:
                        token = auth.refresh_access_token()
                    finally:
                        exc.close()
                    continue
                raise
        else:
            raise RuntimeError("Marketplace authentication failed.")
        with response_context as response:
            content_identity = response.headers.get("X-Content-SHA256")
            if content_identity is not None:
                if not re.fullmatch(r"[0-9a-f]{64}", content_identity):
                    raise RuntimeError("Marketplace download has an invalid content identity.")
                if metadata is not None:
                    metadata["content_sha256"] = content_identity
            raw_length = response.headers.get("Content-Length")
            expected_sha256 = response.headers.get("X-Package-SHA256")
            try:
                expected_length = int(raw_length or "")
            except ValueError as exc:
                raise RuntimeError("Marketplace download has an invalid Content-Length.") from exc
            if expected_length < 1 or expected_length > repository.MAX_ARCHIVE_BYTES:
                raise RuntimeError("Marketplace package exceeds the 20 MiB download limit.")
            if not expected_sha256 or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256):
                raise RuntimeError("Marketplace download has an invalid SHA-256 header.")
            root = package_root.strategies_root()
            root.mkdir(parents=True, exist_ok=True)
            descriptor, raw_path = tempfile.mkstemp(prefix=".marketplace-download-", suffix=".zip", dir=root)
            temporary_path = Path(raw_path)
            digest = hashlib.sha256()
            received = 0
            with os.fdopen(descriptor, "wb") as output:
                while True:
                    chunk = response.read(min(1024 * 1024, repository.MAX_ARCHIVE_BYTES + 1 - received))
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > repository.MAX_ARCHIVE_BYTES:
                        raise RuntimeError("Marketplace package exceeds the 20 MiB download limit.")
                    output.write(chunk)
                    digest.update(chunk)
                    if on_bytes is not None:
                        on_bytes(received, expected_length)
                output.flush()
                os.fsync(output.fileno())
            if received != expected_length:
                raise RuntimeError("Marketplace download length does not match Content-Length.")
            if digest.hexdigest() != expected_sha256.lower():
                raise RuntimeError("Marketplace download SHA-256 does not match the published package.")
            return temporary_path.read_bytes()
    except HTTPError as exc:
        raise _download_request_error(exc) from exc
    except URLError as exc:
        raise transport.MarketplaceRequestError("SERVICE_UNAVAILABLE", None, True) from exc
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def download_and_install(slug: str, version: str, *, require_unused: repository.UsageCheck,
                         on_bytes: Callable[[int, int], None] | None = None) -> dict[str, str]:
    """``on_bytes(received, total)`` follows the package download (the install task's progress);
    ``require_unused`` refuses replacing a package that trading instances use."""
    repository.preflight_install(slug, version, require_unused=require_unused)
    user_id, token = transport._current_user()
    metadata: dict[str, str] = {}
    archive = _download(slug, version, metadata=metadata, on_bytes=on_bytes)
    access_mode = _access_mode(slug)
    installed_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    key = identity_pending_installations.prepare_installation(user_id, slug, version, installed_at)
    result = repository.install_package(slug, version, archive, content_sha256=metadata.get("content_sha256"),
                             access_mode=access_mode, require_unused=require_unused)
    identity_pending_installations.update_pending_installation(key, "installed")
    _record_listing(slug, version)
    try:
        auth.sync_pending_installations(token=token, user_id=user_id)
    except auth.AuthError:
        pass
    return result


# One short attempt per language: the package is installed already, and a language that could not
# be read is recorded the next time the Marketplace page or the strategy's detail is opened.
LISTING_TIMEOUT_SECONDS = 4


def _record_listing(slug: str, version: str) -> None:
    """Record what the Marketplace calls this version now, in every language (``packages.listing``).

    The Marketplace text of a version can be edited after the package was published, so the
    package's own ``marketplace.json`` may carry an older name. Stops at the first language that
    cannot be read; the install itself has succeeded either way."""
    root = package_root.strategies_root()
    for locale in listing.LOCALES:
        try:
            payload = json.loads(transport._request(f"/api/live/strategies/{slug}/{version}", {"locale": locale},
                                                    timeout=LISTING_TIMEOUT_SECONDS))
        except (transport.MarketplaceRequestError, auth.AuthError, RuntimeError, ValueError, OSError):
            return
        listing.record(root, payload.get("strategy") if isinstance(payload, dict) else None, locale)


def _access_mode(slug: str) -> str | None:
    """The strategy's access mode as the Server reports it now; None when it cannot be read, so
    the package is installed without one and every run asks the Server instead."""
    try:
        items = marketplace_account.strategy_access([slug], authenticated=True).get("items")
    except (transport.MarketplaceRequestError, auth.AuthError):
        return None
    mode = next((item.get("mode") for item in items or [] if isinstance(item, dict) and item.get("slug") == slug), None)
    return mode if mode in {"open", "redeem_code"} else None


def restore(*, require_unused: repository.UsageCheck, strategy_slug: str = "") -> dict[str, Any]:
    history = marketplace_account.installation_history()
    rows = history.get("installations")
    if not isinstance(rows, list):
        raise RuntimeError("Marketplace returned invalid installation history.")
    results: list[dict[str, str]] = []
    selected = [row for row in rows if isinstance(row, dict) and (not strategy_slug or row.get("strategy_slug") == strategy_slug)]
    if strategy_slug and not selected:
        return {"restored": [], "results": [{"strategy_slug": strategy_slug, "status": "not_in_history"}]}
    for row in selected:
        slug = row.get("strategy_slug")
        version = row.get("last_installed_version")
        if not isinstance(slug, str) or not isinstance(version, str):
            continue
        marker = package_root.strategies_root() / slug.replace("-", "_") / ".marketplace.json"
        if marker.exists():
            try:
                local = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                local = {}
            status_value = "already_installed" if local.get("slug") == slug and local.get("version") == version else "conflict"
            results.append({"strategy_slug": slug, "version": version, "status": status_value})
            continue
        destination = package_root.strategies_root() / slug.replace("-", "_")
        if destination.exists():
            results.append({"strategy_slug": slug, "version": version, "status": "conflict"})
            continue
        try:
            download_and_install(slug, version, require_unused=require_unused)
        except transport.MarketplaceRequestError as exc:
            if exc.code == "DOWNLOAD_QUOTA_EXCEEDED":
                results.append({"strategy_slug": slug, "version": version, "status": "quota_exceeded"})
                return {
                    "restored": [item["strategy_slug"] for item in results if item["status"] == "restored"],
                    "results": results,
                    "quota_exceeded": {"code": exc.code, **exc.public_details()},
                }
            results.append({"strategy_slug": slug, "version": version, "status": "unavailable"})
            continue
        except RuntimeError:
            results.append({"strategy_slug": slug, "version": version, "status": "unavailable"})
            continue
        results.append({"strategy_slug": slug, "version": version, "status": "restored"})
    return {"restored": [item["strategy_slug"] for item in results if item["status"] == "restored"], "results": results}
