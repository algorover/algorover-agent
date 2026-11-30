"""Standard-library client for the Host application peer used by the product CLIs (D49)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any
import urllib.error
import urllib.request
from urllib.parse import urlsplit


_TOKEN = re.compile(r"^[A-Za-z0-9._~-]{40,512}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


class RuntimePeerClientError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        status: int | None = None,
        failure: dict[str, Any] | None = None,
        request_id: str | None = None,
        effect_unknown: bool = False,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.failure = failure
        self.request_id = request_id or (
            failure.get("request_id") if isinstance(failure, dict) and isinstance(failure.get("request_id"), str) else None
        )
        retry = failure.get("retry") if isinstance(failure, dict) else None
        self.retry_safe = isinstance(retry, dict) and retry.get("safe") is True
        self.retry_advised = isinstance(retry, dict) and retry.get("advised") is True
        self.effect = failure.get("effect") if isinstance(failure, dict) else None
        self.recovery = failure.get("recovery") if isinstance(failure, dict) else None
        self.diagnostic_id = failure.get("diagnostic_id") if isinstance(failure, dict) else None
        self.effect_unknown = effect_unknown or self.effect == "unknown"


# Online catalog reads have an owner deadline of two seconds. Keep the peer
# budget slightly larger without changing lifecycle/trading call semantics.
CATALOG_SEARCH_TIMEOUT_SECONDS = 3.0
# Default fail-fast budget for production peer HTTP.
DEFAULT_TIMEOUT_SECONDS = 5.0
# Local Windows cold starts can exceed five seconds; CLI peer HTTP uses this longer
# local budget.
LOCAL_TIMEOUT_SECONDS = 30.0


class RuntimePeerClient:
    def __init__(
        self,
        connection_path: Path,
        profile: str,
        *,
        expected_runtime_id: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if profile != "live":
            raise ValueError("Runtime peer profile is invalid")
        self.profile = profile
        self.timeout = timeout
        value = _read_connection(connection_path, profile)
        if expected_runtime_id is not None and value["runtime_id"] != expected_runtime_id:
            raise RuntimePeerClientError("peer_runtime_mismatch")
        endpoint = urlsplit(value["endpoint"])
        self.endpoint = f"http://127.0.0.1:{endpoint.port}/peer/{profile}"
        self.token = value["bearer_token"]
        self.runtime_id = value["runtime_id"]
        self._operation_effects: dict[str, str] = {}

    def operation(self, operation_id: str, *, include_output_schema: bool = True) -> dict[str, Any]:
        descriptor = self._post(
            {
                "method": "operation.get",
                "operation_id": operation_id,
                "include_output_schema": include_output_schema,
            }
        )
        effect = descriptor.get("effect")
        if isinstance(effect, str):
            self._operation_effects[operation_id] = effect
        return descriptor

    def execute(
        self,
        operation_id: str,
        schema_revision: str,
        arguments: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        effect = self._operation_effects.get(operation_id)
        effect_may_apply = effect not in {"none", "read_local", "read_remote"}
        return self._post(
            {
                "method": "operation.execute",
                "operation_id": operation_id,
                "schema_revision": schema_revision,
                "arguments": arguments,
            },
            timeout=timeout,
            effect_may_apply=effect_may_apply,
        )

    def job_status(self, job_ref: str) -> dict[str, Any]:
        return self._post({"method": "job.status", "job_ref": job_ref})

    def job_cancel(self, job_ref: str, idempotency_key: str) -> dict[str, Any]:
        return self._post(
            {
                "method": "job.cancel",
                "job_ref": job_ref,
                "idempotency_key": idempotency_key,
            },
            effect_may_apply=True,
        )

    def _post(
        self,
        value: dict[str, Any],
        *,
        timeout: float | None = None,
        effect_may_apply: bool = False,
    ) -> dict[str, Any]:
        body = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(body) > 256 * 1024:
            raise RuntimePeerClientError("peer_request_too_large")
        request = urllib.request.Request(
            self.endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open(
                request, timeout=self.timeout if timeout is None else timeout
            ) as response:
                raw = response.read(256 * 1024 + 1)
        except urllib.error.HTTPError as error:
            try:
                payload = json.loads(error.read(4096))
                failure = payload.get("failure")
                legacy = payload.get("error")
                code = failure.get("code") if isinstance(failure, dict) else (
                    legacy.get("code") if isinstance(legacy, dict) else legacy
                )
            except (AttributeError, json.JSONDecodeError, UnicodeDecodeError):
                failure = None
                code = None
            raise RuntimePeerClientError(
                code if isinstance(code, str) else "peer_http_error",
                status=error.code,
                failure=failure if isinstance(failure, dict) else None,
                request_id=error.headers.get("X-AlgoRover-Request-Id"),
                effect_unknown=(
                    effect_may_apply
                    and not isinstance(failure, dict)
                    and error.code >= 500
                ),
            ) from error
        except (OSError, urllib.error.URLError) as error:
            raise RuntimePeerClientError(
                "peer_unavailable",
                effect_unknown=effect_may_apply,
            ) from error
        if len(raw) > 256 * 1024:
            raise RuntimePeerClientError(
                "peer_response_too_large",
                effect_unknown=effect_may_apply,
            )
        try:
            payload = json.loads(
                raw,
                parse_constant=lambda item: (_ for _ in ()).throw(ValueError(item)),
            )
            result = payload["result"]
        except (KeyError, TypeError, ValueError, json.JSONDecodeError, UnicodeDecodeError) as error:
            raise RuntimePeerClientError(
                "peer_response_invalid",
                effect_unknown=effect_may_apply,
            ) from error
        if not isinstance(result, dict):
            raise RuntimePeerClientError(
                "peer_response_invalid",
                effect_unknown=effect_may_apply,
            )
        return result


def default_connection_path(profile: str) -> Path:
    root = os.environ.get("ALGOROVER_PLUGIN_STATE_ROOT")
    if profile != "live":
        raise RuntimePeerClientError("peer_profile_invalid")
    state = Path(root).expanduser() if root else Path.home() / f".algorover-runtime-{profile}" / "plugins"
    if not state.is_absolute():
        raise RuntimePeerClientError("peer_connection_root_invalid")
    return state / "peers" / f"{profile}.json"


def _read_connection(path: Path, profile: str) -> dict[str, str]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        raise RuntimePeerClientError("peer_connection_missing")
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise RuntimePeerClientError("peer_connection_insecure")
    try:
        value = json.loads(
            path.read_text(encoding="utf-8"),
            parse_constant=lambda item: (_ for _ in ()).throw(ValueError(item)),
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise RuntimePeerClientError("peer_connection_invalid") from error
    required = {"schema", "profile", "endpoint", "bearer_token", "runtime_id"}
    if (
        not isinstance(value, dict)
        or set(value) != required
        or value.get("schema") != "algorover-loopback-connection-v1"
        or value.get("profile") != profile
        or not isinstance(value.get("bearer_token"), str)
        or not _TOKEN.fullmatch(value["bearer_token"])
        or not isinstance(value.get("runtime_id"), str)
        or not _DIGEST.fullmatch(value["runtime_id"])
    ):
        raise RuntimePeerClientError("peer_connection_invalid")
    endpoint = urlsplit(value.get("endpoint", ""))
    if (
        endpoint.scheme != "http"
        or endpoint.hostname != "127.0.0.1"
        or endpoint.port is None
        or endpoint.path != f"/mcp/{profile}"
        or endpoint.username is not None
        or endpoint.password is not None
        or endpoint.query
        or endpoint.fragment
    ):
        raise RuntimePeerClientError("peer_connection_invalid")
    return value
