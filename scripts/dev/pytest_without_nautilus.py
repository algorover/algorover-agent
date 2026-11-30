"""pytest plugin for machines without the custom NautilusTrader wheel (hosted CI).

Load it with ``-p scripts.dev.pytest_without_nautilus``. A test module that cannot be imported because
``nautilus_trader`` is missing, and a test that fails for the same reason, is reported as skipped. It
does nothing when the wheel is installed, so it never hides a failure on a developer machine.
"""

from __future__ import annotations

import importlib.util

import pytest

MISSING = importlib.util.find_spec("nautilus_trader") is None
REASON = "needs the custom NautilusTrader wheel"


def _missing_nautilus(error: BaseException | None) -> bool:
    while error is not None:
        if isinstance(error, ModuleNotFoundError) and (error.name or "").split(".")[0] == "nautilus_trader":
            return True
        error = error.__cause__ or error.__context__
    return False


class _Module(pytest.Module):
    def _getobj(self):
        try:
            return super()._getobj()
        except self.CollectError as error:
            if "No module named 'nautilus_trader" in str(error):
                raise pytest.skip.Exception(REASON, allow_module_level=True) from error
            raise


def pytest_pycollect_makemodule(module_path, parent):
    if MISSING:
        return _Module.from_parent(parent, path=module_path)
    return None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    outcome = yield
    if MISSING and outcome.excinfo is not None and _missing_nautilus(outcome.excinfo[1]):
        outcome.force_exception(pytest.skip.Exception(REASON))
