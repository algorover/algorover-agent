"""Content-addressed MCP App presentation resources."""

from .handoff import dashboard_target_fragment, parse_dashboard_handoff_target
from .resources import (
    ACTIVITIES_RESOURCE,
    AppResource,
    CONFIRMATION_RESOURCE,
    ONBOARDING_RESOURCE,
    SEARCH_RESULTS_RESOURCE,
    VIEW_RESOURCE,
    content_addressed_uri,
    dashboard_redirect_domains,
)

__all__ = [
    "ACTIVITIES_RESOURCE",
    "AppResource",
    "CONFIRMATION_RESOURCE",
    "ONBOARDING_RESOURCE",
    "SEARCH_RESULTS_RESOURCE",
    "VIEW_RESOURCE",
    "content_addressed_uri",
    "dashboard_target_fragment",
    "dashboard_redirect_domains",
    "parse_dashboard_handoff_target",
]
