"""Host-owned maintenance admission; application adapters share one gate."""
from contextlib import contextmanager
from threading import Condition
import time
from typing import Callable, Iterable

from algorover_runtime_host.application.service import BindingFailure


class MaintenanceAdmission:
    def __init__(self, active_jobs: Iterable[Callable[[], list[str]]] = ()) -> None:
        """``active_jobs``: one query per product job executor (``JobExecutor.active``)."""
        self._condition = Condition()
        self._blocked = False
        self._active = 0
        self._active_jobs = tuple(active_jobs)

    @contextmanager
    def enter(self, *, allowed: bool):
        with self._condition:
            if self._blocked and not allowed:
                raise BindingFailure.known_no_effect("runtime_maintenance", retry_safe=False, recovery=None)
            if not allowed:
                self._active += 1
        try:
            yield
        finally:
            with self._condition:
                if not allowed:
                    self._active -= 1
                    self._condition.notify_all()

    def control(self, action: str) -> dict:
        with self._condition:
            if action == "resume":
                self._blocked = False
                return {"maintenance": False, "blockers": []}
            if action != "quiesce":
                raise ValueError("invalid maintenance action")
            self._blocked = True
            deadline = time.monotonic() + 10
            while self._active:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"maintenance": True, "blockers": [{"code": "requests_in_flight"}]}
                self._condition.wait(remaining)
        blockers = []
        for active in self._active_jobs:
            try:
                blockers += [{"job_ref": job_ref, "code": "job_active"} for job_ref in active()]
            except Exception:  # noqa: BLE001 - an unreadable job store must hold the upgrade, not pass it
                blockers.append({"code": "job_store_invalid"})
        return {"maintenance": True, "blockers": blockers}


class AdmittedBinding:
    def __init__(self, owner, gate: MaintenanceAdmission, *, allowed: bool) -> None:
        self.owner, self.gate, self.allowed = owner, gate, allowed

    def invoke(self, arguments):
        with self.gate.enter(allowed=self.allowed):
            return self.owner.invoke(arguments)
