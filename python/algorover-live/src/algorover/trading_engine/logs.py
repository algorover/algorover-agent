"""Recent log lines of one trading account for the trading page (decision D55).

Merges the engine's own log (JSON lines, ``algorover-*.log``) with the Nautilus node log
(``nautilus*.log``): node build, connection, reconciliation, strategy start and stop.
Only the tail of the newest files is read; every line is redacted before it leaves
the engine, and a line longer than ``MAX_LINE`` is cut.

On request (``include_process_output``, protocol 1.3) the answer also carries the tail of
``engine-output.log``: the engine process's stdout and stderr, where a crash traceback
lands. The module reads files only (no Nautilus, no journal), so the supervisor answers
``logs.tail`` from it too while the account's engine is not running.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any

from algorover_core.trading.protocol import ProtocolError

from algorover.platform.logging import redact

MAX_LINES = 500
MAX_LINE = 2000
TAIL_BYTES = 256 * 1024
FILES_PER_KIND = 2
# Beyond the shared redaction: key material and bearer credentials in free text.
_MORE_SECRETS = re.compile(r"((?:private|secret|access)[_-]?key|bearer)(\s*[=:]?\s*)([^\s,;'\")]+)", re.IGNORECASE)
_NAUTILUS = re.compile(r"^(\S+) \[(\w+)\] (?:[A-Z0-9-]+\.)?(.*)$")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
DEFAULT_LINES = 200
# Written by the supervisor's spawn (tradingd/supervisor.py default_spawn).
PROCESS_OUTPUT = "engine-output.log"


def query(account_dir: Path, arguments: dict[str, Any], *, match: tuple[str, ...] = ()) -> dict[str, Any]:
    """The ``logs.tail`` answer for the account directory ``account_dir`` (05 section 4)."""
    try:
        lines = min(max(int(arguments.get("lines", DEFAULT_LINES)), 1), MAX_LINES)
    except (TypeError, ValueError) as error:
        raise ProtocolError("arguments_invalid", "lines must be an integer") from error
    include = arguments.get("include_process_output", False)
    if not isinstance(include, bool):
        raise ProtocolError("arguments_invalid", "include_process_output must be a boolean")
    result: dict[str, Any] = {"lines": tail(account_dir / "logs", lines=lines, match=match)}
    if include:
        result["process_output"] = tail_process_output(account_dir, lines)
    return result


def tail_process_output(account_dir: Path, limit: int) -> dict[str, Any]:
    """The last ``limit`` non-empty lines of the engine's stdout/stderr, oldest first, redacted;
    ``truncated`` when earlier output exists that is not returned."""
    path = account_dir / "logs" / PROCESS_OUTPUT
    try:
        cut = path.stat().st_size > TAIL_BYTES
    except OSError:
        return {"lines": [], "truncated": False}
    raw = [line.rstrip() for line in (_ANSI.sub("", line) for line in _tail_lines(path)) if line.strip()]
    limit = max(1, min(limit, MAX_LINES))
    return {"lines": [_clean(line) for line in raw[-limit:]], "truncated": cut or len(raw) > limit}


def tail(directory: Path, *, lines: int, match: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """The newest ``lines`` entries, oldest first; with ``match``, only raw lines containing one of them."""
    entries: list[dict[str, Any]] = []
    for pattern, parse in (("algorover-*.log", _engine_line), ("nautilus*.log", _nautilus_line)):
        files = sorted(directory.glob(pattern), key=lambda path: path.stat().st_mtime)[-FILES_PER_KIND:]
        for path in files:
            for raw in _tail_lines(path):
                if match and not any(item in raw for item in match):
                    continue
                entry = parse(raw)
                if entry is not None:
                    entry["text"] = _clean(entry["text"])
                    entries.append(entry)
    entries.sort(key=lambda entry: entry["ts"])
    return entries[-max(1, min(lines, MAX_LINES)):]


def _tail_lines(path: Path) -> list[str]:
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - TAIL_BYTES))
            data = handle.read()
    except OSError:
        return []
    text = data.decode("utf-8", errors="replace").splitlines()
    return text[1:] if len(data) >= TAIL_BYTES else text  # the first line may be cut


def _engine_line(raw: str) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    text = str(value.get("message", ""))
    # The context of a line (detail, codes, diagnostic reference) is in params, not in the message.
    params = value.get("params")
    if isinstance(params, dict):
        shown = [f"{key}={item if isinstance(item, str) else json.dumps(item, ensure_ascii=False, default=str)}"
                 for key, item in params.items() if item is not None]
        if shown:
            text = f"{text} · {', '.join(shown)}"
    error = value.get("error")
    if isinstance(error, dict) and error.get("message"):
        text = f"{text} · {error.get('type', 'Error')}: {error['message']}"
    return {"ts": _utc(str(value.get("timestamp", ""))), "level": str(value.get("level", "INFO")), "source": "engine",
            "text": text}


def _nautilus_line(raw: str) -> dict[str, Any] | None:
    match = _NAUTILUS.match(raw)
    if match is None:
        return None
    return {"ts": _utc(match.group(1)), "level": match.group(2), "source": "node", "text": match.group(3)}


def _utc(value: str) -> str:
    # Nautilus writes nanoseconds; datetime takes at most microseconds.
    text = re.sub(r"(\.\d{6})\d+", r"\1", value.replace("Z", "+00:00"))
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _clean(text: str) -> str:
    cleaned = _MORE_SECRETS.sub(r"\1\2[REDACTED]", str(redact(text)))
    return cleaned if len(cleaned) <= MAX_LINE else cleaned[:MAX_LINE] + "…"
