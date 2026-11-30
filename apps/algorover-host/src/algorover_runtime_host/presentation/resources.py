"""Transport-facing MCP App resource descriptors without business state."""

from __future__ import annotations

from dataclasses import dataclass


MCP_APP_MIME_TYPE = "text/html;profile=mcp-app"
CONFIRMATION_RESOURCE = "runtime-confirmation-v1"
ONBOARDING_RESOURCE = "strategy-onboarding-v1"
SEARCH_RESULTS_RESOURCE = "strategy-search-results-v1"
# Every card the model shows with algorover_view_present, one page routed by view kind (ADR 0022).
VIEW_RESOURCE = "runtime-view-v1"
# The activities card of algorover_activities; its links leave for the activity's own https page.
ACTIVITIES_RESOURCE = "activities-v1"
_DASHBOARD_LINK_RESOURCES = frozenset({ONBOARDING_RESOURCE, SEARCH_RESULTS_RESOURCE, VIEW_RESOURCE})


def content_addressed_uri(resource: str, runtime_id: str) -> str:
    prefix = "sha256:"
    if not runtime_id.startswith(prefix) or len(runtime_id) != len(prefix) + 64:
        raise ValueError("MCP App Runtime identity is invalid")
    digest = runtime_id.removeprefix(prefix)
    if any(character not in "0123456789abcdef" for character in digest):
        raise ValueError("MCP App Runtime identity is invalid")
    return f"ui://algorover/{resource}/{digest}.html"


def dashboard_redirect_domains(resource: str, origins: tuple[str, ...]) -> tuple[str, ...]:
    """Allow loopback navigation only for Apps that expose Dashboard actions."""

    return origins if resource in _DASHBOARD_LINK_RESOURCES else ()


@dataclass(frozen=True)
class AppResource:
    uri: str
    name: str
    html: str
    prefers_border: bool = True
    redirect_domains: tuple[str, ...] = ()

    def manifest(self) -> dict[str, object]:
        return {
            "uri": self.uri,
            "name": self.name,
            "mimeType": MCP_APP_MIME_TYPE,
            "_meta": {"ui": {"prefersBorder": self.prefers_border}},
        }

    def contents(self) -> dict[str, object]:
        compatibility_csp: dict[str, object] = {
            "connect_domains": [],
            "resource_domains": [],
        }
        if self.redirect_domains:
            compatibility_csp["redirect_domains"] = list(self.redirect_domains)
        return {
            "uri": self.uri,
            "mimeType": MCP_APP_MIME_TYPE,
            "text": self.html,
            "_meta": {
                "ui": {
                    "prefersBorder": self.prefers_border,
                    "csp": {"connectDomains": [], "resourceDomains": []},
                },
                "openai/widgetPrefersBorder": self.prefers_border,
                "openai/widgetCSP": compatibility_csp,
            },
        }


def app_resource_map(resources: tuple[AppResource, ...]) -> dict[str, AppResource]:
    mapped = {resource.uri: resource for resource in resources}
    if len(mapped) != len(resources) or any(not uri.startswith("ui://algorover/") for uri in mapped):
        raise ValueError("MCP App resources must have unique AlgoRover ui:// URIs")
    return mapped
