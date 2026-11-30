"""Request correlation scoped to one Runtime application invocation."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Iterator


_REQUEST_ID: ContextVar[str | None] = ContextVar("algorover_runtime_request_id", default=None)


@contextmanager
def execution_request(request_id: str) -> Iterator[None]:
    token = _REQUEST_ID.set(request_id)
    try:
        yield
    finally:
        _REQUEST_ID.reset(token)


def current_request_id() -> str | None:
    return _REQUEST_ID.get()
