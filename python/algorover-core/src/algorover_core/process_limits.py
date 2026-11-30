"""Process limits of AlgoRover's long-running processes (Host, trading service, engines)."""

from __future__ import annotations

import logging

LOGGER = logging.getLogger("algorover_core.process_limits")
OPEN_FILES = 4096


def raise_open_file_limit(target: int = OPEN_FILES) -> int | None:
    """Raise the soft open-file limit towards ``target`` (never above the hard limit).

    Service managers start processes with a low soft limit (256 under launchd on macOS);
    a trading engine holds exchange sockets, log files, its journal and one protocol
    connection per client. Returns the soft limit in force, or None where not supported.
    """
    try:
        import resource
    except ImportError:  # Windows has no RLIMIT_NOFILE
        return None
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = target if hard == resource.RLIM_INFINITY else min(target, hard)
    if soft != resource.RLIM_INFINITY and soft < wanted:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
            return wanted
        except (ValueError, OSError):
            LOGGER.warning("could not raise the open-file limit", extra={"params": {"soft": soft, "hard": hard}})
    return soft
