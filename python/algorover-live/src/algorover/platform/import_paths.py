"""Make deep Windows ``sys.path`` entries importable before the native wheel is loaded."""

from __future__ import annotations

import os
import sys


# Match Live filesystem helpers: only deep Windows paths need the extended prefix.
_WINDOWS_IMPORT_PATH_LIMIT = 248


def enable_windows_extended_import_paths() -> None:
    """Prefix only long Windows ``sys.path`` entries with ``\\\\?\\``.

    The previous helper wrote the literal prefix ``\\?\\`` (one backslash) onto
    every drive-letter entry. That is not the Win32 extended-length form, and it
    breaks later imports—including ``credentials.list`` loading this
    module—when Runtime homes are already short enough for LoadLibrary.
    """
    if os.name != "nt":
        return
    converted: list[str] = []
    for entry in sys.path:
        if not entry or entry.startswith("\\\\?\\"):
            converted.append(entry)
            continue
        if len(entry) < _WINDOWS_IMPORT_PATH_LIMIT:
            converted.append(entry)
            continue
        if len(entry) >= 3 and entry[1] == ":":
            converted.append("\\\\?\\" + entry)
        elif entry.startswith("\\\\"):
            converted.append("\\\\?\\UNC\\" + entry[2:])
        else:
            converted.append(entry)
    sys.path[:] = converted
