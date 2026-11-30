"""``runtime.status.get`` and ``app.config.get``: which Runtime and product serve the operations."""

from __future__ import annotations

from typing import Any, Mapping


def runtime_status(runtime_id: str, capabilities: Mapping[str, bool]) -> dict[str, Any]:
    return {"runtime_id": runtime_id, "profile": "live", "capabilities": dict(capabilities)}


def app_config(runtime_id: str) -> dict[str, Any]:
    """What the browser front end shows about this installation."""
    from algorover import __version__
    from algorover.platform.config import marketplace_origin
    from algorover_core.defaults import environment_of_origin
    from algorover.platform.locale import SUPPORTED_LANGUAGES

    origin = marketplace_origin()
    environment = environment_of_origin(origin)
    return {"product": "algorover", "version": __version__, "environment": environment, "marketplace_origin": origin,
            "supported_languages": list(SUPPORTED_LANGUAGES), "runtime_id": runtime_id}
