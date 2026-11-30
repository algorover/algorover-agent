"""Authenticated loopback transport for the local product CLIs (``/peer``, D49)."""

from __future__ import annotations

from dataclasses import dataclass
import hmac

from algorover_core.contracts.errors import (
    ContractError,
    require_bool,
    require_exact_keys,
    require_mapping,
    require_string,
)
from algorover_core.contracts.runtime_manifest import RuntimeProfile

from .peers import RuntimeApplicationPeer
from .failures import attach_outcome_failure


@dataclass(frozen=True)
class PeerHttpResponse:
    status: int
    body: dict[str, object]


class RuntimePeerHttpAdapter:
    """Expose application operations without tunnelling through MCP semantics."""

    def __init__(
        self,
        peers: dict[RuntimeProfile, RuntimeApplicationPeer],
        tokens: dict[RuntimeProfile, str],
    ) -> None:
        if set(peers) != set(tokens) or not peers:
            raise ValueError("peer routes and tokens must have the same profiles")
        self._peers = dict(peers)
        self._tokens = dict(tokens)

    def route_exists(self, route: str) -> bool:
        return route in {f"/peer/{profile.value}" for profile in self._peers}

    def authorize(self, route: str, authorization: str | None) -> bool:
        profile = self._profile(route)
        if profile is None or authorization is None or not authorization.startswith("Bearer "):
            return False
        supplied = authorization.removeprefix("Bearer ")
        return supplied.isascii() and hmac.compare_digest(supplied, self._tokens[profile])

    def handle(self, route: str, request: object, *, request_id: str) -> PeerHttpResponse:
        profile = self._profile(route)
        if profile is None:
            return PeerHttpResponse(404, {"error": {"code": "not_found"}})
        try:
            mapping = require_mapping(request, "peer request")
            method = require_string(mapping.get("method"), "peer method")
            peer = self._peers[profile]
            if method == "operation.get":
                value = require_exact_keys(
                    mapping,
                    required={"method", "operation_id", "include_output_schema"},
                    context="peer operation.get",
                )
                output = peer.operation(
                    require_string(value["operation_id"], "operation_id"),
                    include_output_schema=require_bool(
                        value["include_output_schema"], "include_output_schema"
                    ),
                )
            elif method == "operation.execute":
                value = require_exact_keys(
                    mapping,
                    required={"method", "operation_id", "schema_revision", "arguments"},
                    context="peer operation.execute",
                )
                output = peer.execute(
                    require_string(value["operation_id"], "operation_id"),
                    require_string(value["schema_revision"], "schema_revision"),
                    require_mapping(value["arguments"], "arguments"),
                )
            elif method == "job.status":
                value = require_exact_keys(
                    mapping,
                    required={"method", "job_ref"},
                    context="peer job.status",
                )
                output = peer.job_status(require_string(value["job_ref"], "job_ref"))
            elif method == "job.cancel":
                value = require_exact_keys(
                    mapping,
                    required={"method", "job_ref", "idempotency_key"},
                    context="peer job.cancel",
                )
                output = peer.job_cancel(
                    require_string(value["job_ref"], "job_ref"),
                    require_string(value["idempotency_key"], "idempotency_key"),
                )
            else:
                raise ContractError("peer_method_unavailable", "peer method is unavailable")
            return PeerHttpResponse(
                200,
                {"result": attach_outcome_failure(output, request_id=request_id)},
            )
        except ContractError as error:
            return PeerHttpResponse(400, {"error": {"code": error.code}})

    def _profile(self, route: str) -> RuntimeProfile | None:
        for profile in self._peers:
            if route == f"/peer/{profile.value}":
                return profile
        return None
