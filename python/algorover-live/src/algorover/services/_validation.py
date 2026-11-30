"""Validation of names that become local paths."""

from __future__ import annotations

from pathlib import Path
import re


def safe_config_name(value: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,79}", value):
        raise ValueError("configuration names use lowercase letters, numbers, underscores, and hyphens")
    return value


def safe_directory(parent: Path, name: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", name):
        raise ValueError("invalid local item name")
    path = (parent / name).resolve()
    if path.parent != parent.resolve():
        raise ValueError("invalid local path")
    return path


def safe_run_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", value):
        raise ValueError("invalid run id")
    return value


def safe_strategy_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,79}", value):
        raise ValueError("invalid strategy")
    return value
