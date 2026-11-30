"""What one historical data pull asks of a venue's downloader."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class HistoryPull:
    """One ``pull_data`` call handed to ``venues/<venue>/history.py::pull_history``.

    ``adapter`` is the venue's ``strategies.discovery.AdapterDescriptor``; ``data_type`` is as the
    caller wrote it (``normalized`` is the lower-case, hyphenated form)."""

    catalog_path: Path
    adapter: Any
    instrument_id: str
    data_type: str
    start: datetime
    end: datetime
    bar_type: str | None
    adapter_options: dict[str, Any]

    @property
    def normalized(self) -> str:
        return self.data_type.replace("_", "-").lower()
