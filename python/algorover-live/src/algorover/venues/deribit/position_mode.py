"""Deribit position mode."""

from __future__ import annotations

from algorover.venues.position_mode import ONE_WAY

# One net position per instrument; Deribit has no hedge mode.
FIXED_MODE = ONE_WAY
