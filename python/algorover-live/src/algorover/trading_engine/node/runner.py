"""Runs the node sessions of one engine process on its main thread (decision D11).

Importing this module does not import Nautilus: a ``standby`` engine never builds a node
(design/04 section 2), so Nautilus and the process's single Nautilus logging guard are loaded
when the first session is created (decision D51; prototype Q7 measured about 26 MB for a
standby engine instead of about 240 MB with Nautilus loaded).
"""

from __future__ import annotations

from pathlib import Path
import queue
import signal
import threading
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from algorover.venues.node_blueprint import NodeBlueprint
    from algorover.trading_engine.node.node_host import NodeSession


class NodeRunner:
    """Runs node sessions one at a time on the calling (main) thread."""

    def __init__(self, blueprint_factory: Callable[[list[dict[str, Any]], tuple[str, ...]], "NodeBlueprint"],
                 *, timeouts: dict[str, float] | None = None,
                 init_logging: Callable[[], Any] | None = None,
                 log_directory: Path | None = None) -> None:
        self._blueprint_factory = blueprint_factory
        # Where ``init_logging`` writes the Nautilus log; a strategy that stops itself in on_start
        # only says why there (``node_host.startup._strategy_refusal``). None: no reason is read back.
        self.log_directory = log_directory
        self._requests: queue.Queue[NodeSession | None] = queue.Queue()
        self._shutdown = threading.Event()
        self._signal_handler: Callable[[], None] | None = None
        # Nautilus allows one logging initialisation per process; the guard lives as long
        # as the process so nodes can be rebuilt (D11).
        self._init_logging = init_logging
        self._logging_guard: Any = None
        self._logging_lock = threading.Lock()
        # open_check: Nautilus polls open orders and applies what changed at the venue
        # (fills and cancels whose events were missed); 07 section 6.
        # position_check: Nautilus compares each cached open position's net quantity with the
        # venue's and nets the difference (a platform close of a position it does not own
        # leaves the cache stale under NETTING); 07 section 6.
        # connection: adapters wait up to 30 s for each stream stage themselves (OKX: private
        # and business streams), so the node allows them more than one stage.
        self.timeouts = {"connection": 60.0, "reconciliation": 30.0, "portfolio": 30.0, "disconnection": 10.0,
                         "post_stop": 2.0, "open_check": 10.0, "position_check": 30.0, "check_startup_delay": 10.0,
                         **(timeouts or {})}

    def new_session(self, engine: Any) -> "NodeSession":
        """A new node session; the first one loads Nautilus and initialises its logging."""
        with self._logging_lock:
            if self._init_logging is not None and self._logging_guard is None:
                self._logging_guard = self._init_logging()
        from algorover.trading_engine.node.node_host import NodeSession

        return NodeSession(self, engine)

    def submit(self, session: "NodeSession") -> None:
        self._requests.put(session)

    def on_signal(self, handler: Callable[[], None]) -> None:
        """``handler`` runs (on the main thread) on SIGTERM/SIGINT, with or without a node."""
        self._signal_handler = handler
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: handler())

    def run_forever(self) -> None:
        while not self._shutdown.is_set():
            try:
                session = self._requests.get(timeout=0.5)
            except queue.Empty:
                continue
            if session is None:
                break
            session.run_blocking()

    def shutdown(self) -> None:
        self._shutdown.set()
        self._requests.put(None)
