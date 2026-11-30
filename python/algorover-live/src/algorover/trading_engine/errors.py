"""Errors the layers of the trading engine pass to each other."""

from __future__ import annotations


class NodeUnavailable(Exception):
    """A call into the node failed because it is not running or did not answer in time."""
