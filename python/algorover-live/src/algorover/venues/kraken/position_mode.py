"""Kraken position mode."""

from __future__ import annotations

from algorover.venues.position_mode import ONE_WAY

# Futures book is one net position; the adapter has no hedge switch.
FIXED_MODE = ONE_WAY
