"""Exact Live local MCP projection over the application service."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable
import hmac
import re
import secrets
from threading import Lock

from algorover_runtime_host.application.service import RuntimeApplication
from algorover_runtime_host.application.views import thread_id_from_meta
from algorover_runtime_host.application.view_kinds.catalog import ACCESS_MODES, GLOSSARY, LOCALES, SORTS
from algorover_runtime_host.application.view_kinds.monitor import MODES
from algorover_core.contracts.errors import (
    ContractError,
    ViewParameterError,
    require_exact_keys,
    require_int,
    require_list,
    require_mapping,
    require_string,
)
from algorover_runtime_host.contracts.operation import APP_ONLY_TOOL_NAMES, MODEL_TOOL_NAMES, SurfaceKind
from algorover_runtime_host.contracts.meta_tools import (
    ConnectionListInput,
    ConnectionListOutput,
    ResultPresentInput,
    ResultPresentOutput,
    ResultStateInput,
    ResultStateOutput,
    ToolExecuteInput,
    ToolExecuteOutput,
    ToolGetInput,
    ToolGetOutput,
    ToolSearchInput,
    ToolSearchOutput,
    ViewActInput,
    ViewGetInput,
    ViewOpenInput,
    ViewOutput,
    ViewPresentInput,
    meta_tool_schemas,
)
from algorover_core.contracts.runtime_manifest import RuntimeProfile
from algorover_runtime_host.presentation.resources import (
    AppResource,
    CONFIRMATION_RESOURCE,
    VIEW_RESOURCE,
    app_resource_map,
    content_addressed_uri,
)


MCP_PROTOCOL_VERSION = "2025-06-18"
# Codex reads each card's URI from the thread history and reads it again on reopen, so any
# earlier Runtime's digest of a known resource name serves the current page (ADR 0020).
_APP_RESOURCE_URI = re.compile(r"ui://algorover/([a-z0-9-]+)/[0-9a-f]{64}\.html")
_ROUTES = {
    "/mcp/live": (RuntimeProfile.LIVE, SurfaceKind.ORDINARY),
}


@dataclass(frozen=True)
class ProfileTokens:
    live: str
    live_app: str | None = None

    def __post_init__(self) -> None:
        if len(self.live) < 32 or not self.live.isascii():
            raise ValueError("the profile token must be at least 32 characters")
        if self.live_app is not None:
            if len(self.live_app) < 32 or not self.live_app.isascii():
                raise ValueError("the App profile token must be at least 32 characters")
            if self.live_app == self.live:
                raise ValueError("all profile token audiences must be distinct")

    def accepts(self, profile: RuntimeProfile, surface: SurfaceKind, authorization: str | None) -> bool:
        prefix = "Bearer "
        if authorization is None or not authorization.startswith(prefix):
            return False
        supplied = authorization[len(prefix) :]
        if not supplied.isascii():
            return False
        if surface is SurfaceKind.APP:
            expected = self.live_app
            if expected is None:
                return False
        else:
            expected = self.live
        return hmac.compare_digest(supplied, expected)


@dataclass(frozen=True)
class McpResponse:
    status: int
    body: dict[str, object] | None
    session_id: str | None = None


def _agent_name(client_info: object) -> str:
    name = client_info.get("name") if isinstance(client_info, dict) else None
    if isinstance(name, str):
        normalized = name.strip().lower()
        if normalized in {"codex", "codex-cli", "codex-mcp-client"}:
            return "codex"
        if normalized in {"claude", "claude-code", "claude-cli"}:
            return "claude"
    return "other"


class McpAdapter:
    """MCP is a peer adapter; it never calls Dashboard or remote MCP."""

    def __init__(
        self,
        application: RuntimeApplication,
        tokens: ProfileTokens,
        app_resources: tuple[AppResource, ...] | None = None,
        runtime_id: str | None = None,
        runtime_version: str = "1.1.0",
        runtime_readiness: Callable[[RuntimeProfile], bool] | None = None,
    ) -> None:
        self._application = application
        self._tokens = tokens
        self._app_resources = app_resource_map(app_resources or ())
        self._resources_by_name = {
            match.group(1): resource
            for resource in self._app_resources.values()
            if (match := _APP_RESOURCE_URI.fullmatch(resource.uri)) is not None
        }
        if runtime_id is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", runtime_id):
            raise ValueError("Runtime identity is invalid")
        self._runtime_id = runtime_id
        self._confirmation_uri = None if runtime_id is None else content_addressed_uri(CONFIRMATION_RESOURCE, runtime_id)
        self._view_uri = None if runtime_id is None else content_addressed_uri(VIEW_RESOURCE, runtime_id)
        self._runtime_version = runtime_version
        self._runtime_readiness = runtime_readiness
        self._session_agents: dict[tuple[RuntimeProfile, str], str] = {}
        self._session_lock = Lock()

    def handle(
        self,
        *,
        route: str,
        authorization: str | None,
        request: object,
        protocol_version: str | None = None,
        session_id: str | None = None,
    ) -> McpResponse:
        route_owner = _ROUTES.get(route)
        if route_owner is None:
            return McpResponse(404, {"error": "not_found"})
        profile, surface = route_owner
        if not self._tokens.accepts(profile, surface, authorization):
            return McpResponse(401, {"error": "unauthorized"})
        try:
            raw = require_mapping(request, "JSON-RPC request")
            method_value = raw.get("method")
            if method_value != "initialize" and protocol_version != MCP_PROTOCOL_VERSION:
                return McpResponse(400, {"error": "unsupported_protocol_version"})
            is_notification = "id" not in raw
            rpc = require_exact_keys(
                request,
                required={"jsonrpc", "method"},
                optional={"id", "params", "_meta"},
                context="JSON-RPC request",
            )
            if rpc["jsonrpc"] != "2.0":
                raise ContractError("invalid_request", "jsonrpc must be 2.0")
            request_id = rpc.get("id")
            if not is_notification and type(request_id) not in {str, int}:
                raise ContractError("invalid_request", "request id must be string or integer")
            method = require_string(rpc["method"], "method")
            params = rpc.get("params", {})
            if is_notification:
                if method != "notifications/initialized":
                    return McpResponse(202, None)
                require_exact_keys(params, required=set(), optional={"_meta"}, context="initialized notification")
                return McpResponse(202, None)
            agent = self._session_agents.get((profile, session_id), "other") if session_id else "other"
            result = self._dispatch(profile, surface, method, params, agent=agent)
            new_session = None
            if method == "initialize" and isinstance(params, dict):
                new_session = secrets.token_urlsafe(24)
                with self._session_lock:
                    if len(self._session_agents) >= 256:
                        del self._session_agents[next(iter(self._session_agents))]
                    self._session_agents[(profile, new_session)] = _agent_name(params.get("clientInfo"))
            return McpResponse(200, {"jsonrpc": "2.0", "id": request_id, "result": result}, new_session)
        except ContractError as error:
            request_id = request.get("id") if isinstance(request, dict) else None
            rpc_code = -32601 if error.code == "method_not_found" else -32600 if error.code in {"invalid_request", "missing_field"} else -32602
            return McpResponse(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": rpc_code, "message": error.code},
                },
            )

    def authorize(self, route: str, authorization: str | None) -> bool:
        route_owner = _ROUTES.get(route)
        return route_owner is not None and self._tokens.accepts(route_owner[0], route_owner[1], authorization)

    def route_exists(self, route: str) -> bool:
        return route in _ROUTES

    @property
    def runtime_id(self) -> str | None:
        return self._runtime_id

    @property
    def registry_digest(self) -> str:
        return self._application.registry.registry_digest

    def authorize_control(self, authorization: str | None) -> bool:
        return self._tokens.accepts(RuntimeProfile.LIVE, SurfaceKind.APP, authorization)

    def _dispatch(
        self, profile: RuntimeProfile, surface: SurfaceKind, method: str, params_value: object, *, agent: str
    ) -> dict[str, object]:
        params = require_mapping(params_value, "params")
        if method == "initialize":
            require_exact_keys(
                params,
                required={"protocolVersion"},
                optional={"capabilities", "clientInfo", "_meta"},
                context="initialize params",
            )
            if params["protocolVersion"] != MCP_PROTOCOL_VERSION:
                raise ContractError("unsupported_protocol", "protocol version is unsupported")
            server_info: dict[str, object] = {
                "name": f"algorover-runtime-{profile.value}-{surface.value}",
                "version": self._runtime_version,
            }
            if self._runtime_id is not None:
                server_info["runtimeId"] = self._runtime_id
            if self._runtime_readiness is not None:
                server_info["runtimeReady"] = self._runtime_readiness(profile)
            return {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": server_info,
            }
        if method == "ping":
            require_exact_keys(params, required=set(), optional={"_meta"}, context="ping params")
            return {}
        if method == "resources/list":
            require_exact_keys(params, required=set(), optional={"cursor", "_meta"}, context="resources/list params")
            return {"resources": [resource.manifest() for resource in self._app_resources.values()]}
        if method == "resources/read":
            request = require_exact_keys(
                params,
                required={"uri"},
                optional={"_meta"},
                context="resources/read params",
            )
            uri = require_string(request["uri"], "resource uri")
            resource = self._app_resources.get(uri)
            if resource is None and (match := _APP_RESOURCE_URI.fullmatch(uri)) is not None:
                resource = self._resources_by_name.get(match.group(1))
            if resource is None:
                raise ContractError("result_unavailable", "MCP App resource is unavailable")
            return {"contents": [{**resource.contents(), "uri": uri}]}
        if method == "tools/list":
            require_exact_keys(params, required=set(), optional={"cursor", "_meta"}, context="tools/list params")
            return {"tools": _tool_manifest(MODEL_TOOL_NAMES, confirmation_uri=self._confirmation_uri, view_uri=self._view_uri)}
        if method != "tools/call":
            raise ContractError("method_not_found", "method is unavailable")
        call = require_exact_keys(
            params, required={"name", "arguments"}, optional={"_meta"}, context="tools/call params"
        )
        name = require_string(call["name"], "tool name")
        arguments = require_mapping(call["arguments"], "tool arguments")
        allowed = {*MODEL_TOOL_NAMES, *APP_ONLY_TOOL_NAMES}
        if name not in allowed:
            raise ContractError("operation_unavailable", "tool is unavailable")
        if name in MODEL_TOOL_NAMES:
            self._application.observe_client_context(profile, agent)
        return self._call_tool(profile, name, arguments, thread_id=thread_id_from_meta(call.get("_meta")))

    def _call_tool(
        self, profile: RuntimeProfile, name: str, arguments: dict[str, object], *, thread_id: str | None = None
    ) -> dict[str, object]:
        if name == "algorover_connection_list":
            ConnectionListInput.from_dict(arguments)
            value = self._application.connection_list(profile)
            ConnectionListOutput.from_dict(value)
            return _tool_result(value)
        if name == "algorover_tool_search":
            request = ToolSearchInput.from_dict(arguments)
            value = self._application.search_tools(profile, query=request.query, toolkits=request.toolkits, effects=request.effects, limit=request.limit)
            ToolSearchOutput.from_dict(value)
            return _tool_result(value)
        if name == "algorover_tool_get":
            request = ToolGetInput.from_dict(arguments)
            value = self._application.get_tools(profile, request.operation_ids, include_output_schema=request.include_output_schema)
            ToolGetOutput.from_dict(value, include_output_schema=request.include_output_schema)
            return _tool_result(value)
        if name == "algorover_tool_execute":
            request = ToolExecuteInput.from_dict(arguments)
            value = self._application.execute_tools(profile, request.calls, thread_id=thread_id)
            ToolExecuteOutput.from_dict(value)
            return _tool_result(value)
        if name == "algorover_result_present":
            request = ResultPresentInput.from_dict(arguments)
            value = self._application.present_result(profile, request.result_ref)
            ResultPresentOutput.from_dict(value)
            metadata = self._application.result_metadata(profile, request.result_ref)
            if self._confirmation_uri is None:
                raise ContractError("result_unavailable", "MCP App resource is unavailable")
            # result_ref is also in structuredContent: Codex has dropped result _meta (#33717).
            return _tool_result(
                value,
                metadata={"openai/outputTemplate": self._confirmation_uri, "algorover/confirmation": metadata},
                text=_confirmation_text(metadata["snapshot"]),
            )
        if name == "algorover_result_state":
            request = ResultStateInput.from_dict(arguments)
            value = self._application.result_state(profile, request)
            ResultStateOutput.from_dict(value)
            return _tool_result(value)
        if name == "algorover_view_present":
            request = ViewPresentInput.from_dict(arguments)
            try:
                value, text = self._application.view_present(profile, request, thread_id)
            except ViewParameterError as error:
                # The params are the model's to correct: a tool error it reads, not a protocol error.
                return _tool_result({"error": error.details()}, text=error.text(), is_error=True)
            ViewOutput.from_dict(value)
            return _tool_result(value, metadata={"algorover/view": {"view_id": value["view_id"], "kind": value["kind"]}}, text=text)
        if name == "algorover_view_open":
            value = self._application.view_open(profile, ViewOpenInput.from_dict(arguments), thread_id)
        elif name == "algorover_view_get":
            value = self._application.view_get(profile, ViewGetInput.from_dict(arguments), thread_id)
        else:
            value = self._application.view_act(profile, ViewActInput.from_dict(arguments), thread_id)
        ViewOutput.from_dict(value)
        return _tool_result(value, metadata={"algorover/view": {"view_id": value["view_id"]}},
                            text=value["model_summary"] or f"AlgoRover {value['kind']} view: {value['status']}.")


# The only model tool whose use is a choice of what to show; its kinds are the in-chat cards (ADR 0022, 0023).
# Closed values are listed from the constants the cards check, so the model never has to guess a name.
_VIEW_PRESENT_DESCRIPTION = (
    "Show one AlgoRover card in the conversation. The Runtime keeps its state; the card stays correct after a "
    "reload and updates itself. Kinds and params: "
    "backtest {job_ref} after backtest.run.start, or {run_ref} for a saved run; "
    "configuration {strategy_slug, strategy_version, configuration?} to review and edit the saved panel of an "
    "installed strategy and backtest it; a strategy that is not installed has none, and its rules, validation and "
    "risks are read with catalog.strategy.inspect instead (Live); "
    f"monitor {{venue, mode, instance_id}} for a running strategy, where the user can also stop it; mode is one of "
    f"{', '.join(MODES)} (Live); "
    "incident {reference?} to diagnose a failure, or list recent ones without a reference (Live); "
    "task {} for this conversation's progress from needs to a running strategy; "
    f"leaderboard {{sort?, query?, locale?, access?}} for Marketplace pages, sort one of {', '.join(SORTS)}, where "
    f"access ({', '.join(ACCESS_MODES)}) redeem_code lists the strategies that need an agent redeem code and open "
    "those without one (Live); installed {locale?}; "
    f"glossary {{metrics?, locale?}} to explain metric names, metrics a list of: {', '.join(GLOSSARY)}. "
    f"locale is one of {', '.join(LOCALES)}. "
    "The text result says what the card shows; do not repeat the card's numbers at length. Invalid params "
    "answer an error result naming the field and the accepted values: correct them and call again."
)


def _tool_result(
    structured: dict[str, object],
    *,
    metadata: dict[str, object] | None = None,
    text: str = "AlgoRover Runtime operation completed.",
    is_error: bool = False,
) -> dict[str, object]:
    result = {
        "content": [{"type": "text", "text": text}],
        "structuredContent": structured,
    }
    if is_error:
        result["isError"] = True
    if metadata is not None:
        result["_meta"] = metadata
    return result


def _confirmation_text(snapshot: dict[str, object]) -> str:
    """What the model reads when a confirmation is presented, card or no card (hosts without Apps)."""
    return (
        f"Confirmation required: {snapshot['title']}.\n{snapshot['summary']}\n"
        "The user reviews and confirms this exact intent in the AlgoRover confirmation card (or the Dashboard). "
        "Do not run the operation again and do not claim it has run; read its state afterwards."
    )


def _tool_manifest(names=MODEL_TOOL_NAMES, *, confirmation_uri: str | None = None, view_uri: str | None = None) -> list[dict[str, object]]:
    schemas = meta_tool_schemas()
    tools = []
    for name in names:
        tool = {
            "name": name,
            "title": name.replace("algorover_", "").replace("_", " ").title(),
            "description": _VIEW_PRESENT_DESCRIPTION if name == "algorover_view_present" else "AlgoRover Runtime Host fixed meta tool.",
            "inputSchema": schemas[name]["input"],
            "outputSchema": schemas[name]["output"],
            "annotations": {
                "readOnlyHint": name != "algorover_tool_execute",
                "destructiveHint": False,
                "idempotentHint": name != "algorover_tool_execute",
                "openWorldHint": name == "algorover_tool_execute",
            },
        }
        if name == "algorover_result_present" and confirmation_uri is not None:
            # Hosts take a card's URI from the tool definition, not from the result (Codex reads
            # only the definition), so the confirmation card is declared here.
            tool["_meta"] = {"ui": {"resourceUri": confirmation_uri}, "openai/outputTemplate": confirmation_uri}
        if name == "algorover_view_present" and view_uri is not None:
            tool["_meta"] = {"ui": {"resourceUri": view_uri}, "openai/outputTemplate": view_uri}
        tools.append(tool)
    return tools
