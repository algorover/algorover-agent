"""Host process logging: one line per record on stderr.

The user-level service definition sends the Host's stderr to ``runtime/logs/host.log``
(``apps/algorover-bootstrap/services.mjs``). A diagnostic reference a user reports
(``diag_...``) is found there together with the failing operation and its traceback.
"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

# Named ``extra`` fields printed as ``key=value``. ``params`` keeps its text, including
# exception messages. Only the length is bounded. The log message and an attached
# traceback are left unchanged.
_FIELDS = ("event", "operation_id", "request_id", "diagnostic_id", "code", "result")
_MAX_PARAM_TEXT = 1000


def _bounded(value: Any, seen: set[int] | None = None) -> Any:
    seen = seen if seen is not None else set()
    if isinstance(value, str):
        return value if len(value) <= _MAX_PARAM_TEXT else value[:_MAX_PARAM_TEXT] + "…"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return _bounded(value.decode("utf-8", "replace"), seen)
    if isinstance(value, (list, tuple, set)):
        return [_bounded(item, seen) for item in list(value)[:20]]
    if isinstance(value, dict):
        identity = id(value)
        if identity in seen:
            return "…"
        seen.add(identity)
        return {str(key)[:80]: _bounded(item, seen) for key, item in list(value.items())[:40]}
    return _bounded(str(value), seen)


class HostLogFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        parts = [f"{name}={getattr(record, name)}" for name in _FIELDS if getattr(record, name, None)]
        try:
            params = _bounded(getattr(record, "params", None))
            rendered = "" if params in (None, "", {}, []) else json.dumps(
                params, ensure_ascii=False, separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            rendered = ""
        if rendered and rendered != "{}":
            parts.append("params=" + rendered)
        if not parts:
            return text
        fields = " ".join(parts)
        head, separator, rest = text.partition("\n")
        return f"{head} [{fields}]{separator}{rest}"


def configure_host_logging(level: int = logging.INFO) -> None:
    """Route every logger without its own handler to stderr (once, at Host start)."""
    root = logging.getLogger()
    if any(getattr(handler, "_algorover_host", False) for handler in root.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(HostLogFormatter())
    handler._algorover_host = True  # type: ignore[attr-defined]
    root.addHandler(handler)
    root.setLevel(level)
