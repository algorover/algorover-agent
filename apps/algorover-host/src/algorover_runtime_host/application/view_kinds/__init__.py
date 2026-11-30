"""The in-chat card kinds the model shows with ``algorover_view_present`` (ADR 0022, ADR 0023)."""

from __future__ import annotations

from .backtest import BacktestView
from .catalog import GlossaryView, InstalledView, LeaderboardView
from .common import ViewOwners
from .configuration import ConfigurationView
from .incident import IncidentView
from .monitor import MonitorView
from .task import TaskView, task_events


def presented_kinds(owners: ViewOwners) -> dict[str, object]:
    """Every presented kind by name."""
    kinds = (BacktestView(owners), ConfigurationView(owners), MonitorView(owners), IncidentView(owners), TaskView(owners),
             LeaderboardView(owners), InstalledView(owners), GlossaryView())
    return {kind.name: kind for kind in kinds}


__all__ = ["ViewOwners", "presented_kinds", "task_events"]
