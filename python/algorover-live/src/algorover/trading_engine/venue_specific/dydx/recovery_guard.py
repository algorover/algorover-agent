"""Short critical section for the recovery thread's journal access; it covers no network wait."""

from contextlib import contextmanager
from typing import Any, Iterator

from algorover.trading_engine.store.journal import JournalUnavailable


@contextmanager
def recovery_journal_access(engine: Any) -> Iterator[None]:
    """Once the close token is set, the recovery task may not access the journal again."""
    with engine._dydx_recovery_journal_gate:
        if engine._stopping.is_set():
            raise JournalUnavailable("dYdX recovery engine stopping")
        yield
