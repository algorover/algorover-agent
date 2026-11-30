"""Why a node did not connect: what each client's connect call was waiting on or raised, and the refusal Nautilus logged."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import linecache
from pathlib import Path
import re
import time
from typing import Any, Callable
from algorover.platform.logging import public_error_text, public_text


# Causes a failed connect is shown with (``connection_failed`` parameters ``cause``); the
# credential check's result codes, plus ``no_answer`` when the venue never answered in time.
CONNECTION_CAUSES = frozenset({"authentication_failed", "permission_missing", "ip_not_allowed", "clock_skew",
                               "timestamp_rejected", "environment_mismatch", "region_restricted", "network_unreachable",
                               "venue_rate_limited", "venue_unavailable"})


# A strategy that stops itself in on_start writes its reason only to the Nautilus log. The log writer is a
# separate thread, so the line is awaited this long after a flush; at most this many new bytes are read.
_REFUSAL_LOG_WAIT = 1.0


_REFUSAL_LOG_BYTES = 64 * 1024


def _nautilus_log_mark(directory: Path | None) -> tuple[Path, int] | None:
    """The engine's current Nautilus log file and its size, taken before a strategy starts."""
    if directory is None:
        return None
    try:
        newest = max(directory.glob("nautilus*.log"), key=lambda path: path.stat().st_mtime, default=None)
        return (newest, newest.stat().st_size) if newest is not None else None
    except OSError:
        return None


def _logged_refusal(mark: tuple[Path, int] | None, logger_name: str) -> str | None:
    """The last ERROR ``logger_name`` wrote after ``mark``, without Nautilus' own state-trigger line.

    Strategies start one at a time on the node loop, so what this logger wrote after the mark is the
    strategy's own on_start. Nautilus then logs ``InvalidStateTrigger('STOPPED -> START_COMPLETED')``
    for the same logger (``Component.start`` completes after the strategy stopped); that says nothing.
    """
    if mark is None:
        return None
    path, offset = mark
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            text = handle.read(_REFUSAL_LOG_BYTES).decode("utf-8", "replace")
    except OSError:
        return None
    # "<ts> [ERROR] <trader id>.<logger name>: <message>"
    pattern = re.compile(rf"\[ERROR\] \S+?\.{re.escape(logger_name)}: (.+)$")
    found = None
    for line in text.splitlines():
        match = pattern.search(line)
        if match and not match.group(1).startswith("InvalidStateTrigger("):
            found = match.group(1).strip()
    return found


# Binance's connect-time refusal of reduce-only orders in hedge (dual side) mode.
_HEDGE_MODE_REFUSAL = re.compile(r"Hedge Mode", re.IGNORECASE)


@dataclass
class _ConnectRecord:
    """How one venue client's connect went, for the startup failure detail."""

    channel: str
    client_id: str
    coroutine: Any = None
    error: BaseException | None = None
    raised_at: str | None = None    # the adapter step the error came out of, taken when it was raised
    started: float | None = None    # time.monotonic() when the connect began
    failed_after: float | None = None


def _recording_connect(original: Callable[[], Any], record: _ConnectRecord) -> Callable[[], Any]:
    async def connect() -> None:
        record.started = time.monotonic()
        record.coroutine = original()
        try:
            await record.coroutine
        except (Exception, asyncio.CancelledError) as error:  # cancelled: the node gave up waiting
            # Now: whoever reads the task's result later re-raises and extends the traceback.
            record.error, record.raised_at = error, _raised_at(error)
            record.failed_after = time.monotonic() - record.started
            raise

    return connect


# Errors of a request the adapter cancels while it disconnects: the node gave up waiting, so
# the cause is the step the request belonged to, not the cancellation.
_SHUTDOWN_CANCELLATION = re.compile(r"disconnecting or shutting down|request cancel", re.IGNORECASE)


def _connect_outcome(record: _ConnectRecord, timeout: float) -> str:
    if record.error is not None:
        step = record.raised_at
        cancelled = isinstance(record.error, asyncio.CancelledError) or _SHUTDOWN_CANCELLATION.search(str(record.error))
        if cancelled and (record.failed_after is None or record.failed_after >= 0.9 * timeout):
            return f"no answer within {timeout:g} s at `{step or 'unknown step'}`"
        # Failed on its own (a cancellation this early was not the node giving up).
        after = f" after {record.failed_after:.1f} s" if record.failed_after is not None else ""
        return public_error_text(record.error) + (f" at `{step}`" if step else "") + after
    if record.coroutine is None:
        return "did not start connecting"
    if record.coroutine.cr_frame is None:
        return "finished without reporting a connection"
    step, url = _awaiting(record.coroutine)
    return f"no answer within {timeout:g} s at `{step}`" + (f" ({url})" if url else "")


def _awaiting(coroutine: Any) -> tuple[str, str | None]:
    """Where a suspended connect waits: the adapter's statement, the innermost adapter
    statement below it, and the endpoint of the client it waits on."""
    frames = []
    current = coroutine
    while current is not None and getattr(current, "cr_frame", None) is not None:
        frames.append((current.cr_frame, current.cr_frame.f_lineno))
        current = getattr(current, "cr_await", None)
    frames = _adapter_frames(frames)
    if not frames:
        return "unknown step", None
    return _step(frames), _endpoint(frames[0][0], _line(*frames[0]))


def _raised_at(error: BaseException) -> str | None:
    """The adapter step an error came out of (its traceback), as ``_awaiting`` names it."""
    frames = []
    trace = error.__traceback__
    while trace is not None:
        frames.append((trace.tb_frame, trace.tb_lineno))  # the frame's own line moved on since
        trace = trace.tb_next
    frames = _adapter_frames(frames)
    return _step(frames) if frames else None


def _adapter_frames(frames: list[tuple[Any, int]]) -> list[tuple[Any, int]]:
    """``(frame, line)`` of the adapter's own code: not asyncio, not this module's connect wrapper."""
    return [(frame, line) for frame, line in frames if frame.f_code.co_filename != __file__
            and "asyncio" not in frame.f_code.co_filename.replace("\\", "/").split("/")]


def _line(frame: Any, lineno: int) -> str:
    return linecache.getline(frame.f_code.co_filename, lineno).strip().removeprefix("await ") or frame.f_code.co_name


def _step(frames: list[tuple[Any, int]]) -> str:
    """The adapter's statement, and the innermost statement below it when different."""
    first, last = _line(*frames[0]), _line(*frames[-1])
    return first if len(frames) == 1 or first == last else f"{first} → {last}"


_CLIENT_ATTRIBUTE = re.compile(r"self\.(\w+)\.")


def _endpoint(frame: Any, line: str) -> str | None:
    """The ``url`` of the client object named in ``line`` (``self._ws_client.wait…``), if it has one."""
    match = _CLIENT_ATTRIBUTE.search(line)
    owner = frame.f_locals.get("self")
    if match is None or owner is None:
        return None
    try:
        url = getattr(getattr(owner, match.group(1)), "url", None)
    except Exception:  # noqa: BLE001 - diagnostics must not raise
        return None
    return public_text(url) if isinstance(url, str) and url else None
