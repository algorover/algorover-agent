"""Native platform recipes with an explicit, minimum-checked CPython ABI."""

from __future__ import annotations

import json
from pathlib import Path
import re


MATRIX = Path(__file__).with_name("runtime-matrix.json")


def python_minor(target_id: str) -> str:
    match = re.search(r"-cp([3-9])([0-9]+)$", target_id)
    if match is None or tuple(map(int, match.groups())) < (3, 12):
        raise ValueError(f"Runtime target requires CPython>=3.12: {target_id}")
    return ".".join(match.groups())


def target_recipe(target_id: str) -> dict:
    minor = python_minor(target_id)
    base = target_id.rsplit("-cp", 1)[0]
    matrix = json.loads(MATRIX.read_text(encoding="utf-8"))
    matches = [item for item in matrix["targets"] if item["id"].rsplit("-cp", 1)[0] == base]
    if len(matches) != 1:
        raise ValueError(f"unknown native platform recipe: {target_id}")
    return {**matches[0], "id": target_id, "python": {
        "implementation": "cpython", "version": minor, "abi": target_id.rsplit("-", 1)[1],
    }}


def target_platform(target_id: str) -> str:
    recipe = target_recipe(target_id)
    return f"{recipe['os']}-{recipe['arch']}"
