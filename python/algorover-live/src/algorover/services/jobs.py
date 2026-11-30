"""``job.status.get`` / ``job.cancel`` over the subprocess job executor, per account."""

from __future__ import annotations

from typing import Any

from algorover_core.runtime_jobs import JobExecutor

from algorover.services.identity import IdentityService


class JobsService:
    def __init__(self, jobs: JobExecutor, identity: IdentityService) -> None:
        self.jobs = jobs
        self.identity = identity

    def status(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.jobs.status(str(arguments["job_ref"]), owner_scope=self.identity.current_account())

    def list(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"jobs": self.jobs.list(owner_scope=self.identity.current_account(),
                                       limit=int(arguments.get("limit", 50)))}

    def cancel(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.jobs.cancel(str(arguments["job_ref"]), str(arguments["idempotency_key"]),
                                owner_scope=self.identity.current_account())
