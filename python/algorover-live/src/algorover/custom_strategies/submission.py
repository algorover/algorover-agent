"""Send one saved custom strategy revision to the strategy submissions service for manual review.

The service (repository ``algorover-strategy-submissions``) keeps the package and tells the user
only that it was received; review happens there, outside the product. The request carries the
user's Live access token, which the service checks with the Marketplace's ``GET /api/me``.
"""

from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zipfile

from algorover_core import defaults

from algorover import __version__
from algorover.custom_strategies.package import check_limits, content_digests, package_files
from algorover.identity.errors import AuthError

# ALGOROVER_SUBMISSIONS_ORIGIN overrides the environment's default (``algorover_core.defaults``). The
# installed product's launch chain does not forward that variable, so the local environment
# (``build.sh local``/``dev``) uses the service's default listener instead.
ORIGIN_ENV = "ALGOROVER_SUBMISSIONS_ORIGIN"
META_HEADER = "X-AlgoRover-Submission"
TIMEOUT_SECONDS = 120
MAX_RESPONSE_BYTES = 64 * 1024
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)


class SubmissionUnconfigured(RuntimeError):
    pass


class SubmissionFailure(Exception):
    """The service answered with an error. ``rejected`` means the package or its description
    was refused (shown to the user); otherwise ``status``/``code`` decide the owner failure."""

    def __init__(self, status: int, code: str, rejected: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.rejected = rejected


def submissions_origin() -> str:
    default = defaults.environment(os.environ.get("ALGOROVER_ENV")).submissions_origin
    origin = os.environ.get(ORIGIN_ENV, default).strip().rstrip("/")
    if not origin:
        raise SubmissionUnconfigured(f"{ORIGIN_ENV} is not set")
    parts = urlsplit(origin)
    allowed = parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in {"127.0.0.1", "localhost", "::1"})
    if not allowed or not parts.netloc or parts.path or parts.query or parts.fragment or parts.username or parts.password:
        raise SubmissionUnconfigured(f"{ORIGIN_ENV} must be an HTTPS origin (HTTP only for loopback)")
    return origin


def build_archive(directory: Path) -> tuple[bytes, str]:
    """The revision's package files as a deterministic ZIP, and their content digest."""
    files = package_files(directory)
    check_limits(files)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for relative in sorted(files):
            info = zipfile.ZipInfo(relative, date_time=_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, files[relative].read_bytes())
    return buffer.getvalue(), content_digests(directory)["content_digest"]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


_opener = build_opener(_NoRedirect)


def _open(request: Request, timeout: int):  # test seam
    return _opener.open(request, timeout=timeout)


def upload(origin: str, archive: bytes, meta: dict[str, Any], *, token: str, timeout: int = TIMEOUT_SECONDS,
           opener: Callable[[Request, int], Any] = _open) -> dict[str, Any]:
    """POST the package. A 401 raises ``AuthError`` so the caller refreshes the token once."""
    encoded = base64.urlsafe_b64encode(json.dumps(meta, ensure_ascii=False).encode("utf-8")).decode("ascii").rstrip("=")
    request = Request(f"{origin}/v1/submissions", data=archive, method="POST", headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/zip",
        "Accept": "application/json",
        META_HEADER: encoded,
        "User-Agent": f"algorover/{__version__}",
    })
    try:
        with opener(request, timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        body = error.read(MAX_RESPONSE_BYTES + 1)
        error.close()
        failure = _error_body(body)
        code = str(failure.get("code") or f"http_{error.code}")
        if error.code == 401:
            raise AuthError("INVALID_TOKEN", status=401) from error
        if error.code in {400, 413, 422}:
            rejected = {"code": code, "reason": str(failure.get("reason") or code),
                        "path": str(failure.get("path") or ""), "message": str(failure.get("message") or "")[:500]}
            raise SubmissionFailure(error.code, code, rejected) from error
        raise SubmissionFailure(error.code, code) from error
    if len(body) > MAX_RESPONSE_BYTES:
        raise SubmissionFailure(502, "response_too_large")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise SubmissionFailure(502, "response_invalid") from error
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise SubmissionFailure(502, "response_invalid")
    return payload


def _error_body(body: bytes) -> dict[str, Any]:
    try:
        error = json.loads(body.decode("utf-8")).get("error")
    except (UnicodeDecodeError, ValueError, AttributeError):
        return {}
    return error if isinstance(error, dict) else {}
