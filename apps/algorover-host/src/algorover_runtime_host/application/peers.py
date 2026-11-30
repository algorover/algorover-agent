"""The application peer behind ``/peer``: the local product CLIs (D49)."""

from __future__ import annotations

import secrets
from typing import Any

from algorover_runtime_host.contracts.meta_tools import ToolExecutionCall
from algorover_runtime_host.contracts.operation import RuntimeProfile

from .service import RuntimeApplication


class RuntimeApplicationPeer:
    """One profile-scoped entry to the same application used by MCP."""

    def __init__(self, application: RuntimeApplication, profile: RuntimeProfile) -> None:
        self._application = application
        self.profile = profile

    def operation(
        self,
        operation_id: str,
        *,
        include_output_schema: bool = True,
    ) -> dict[str, object]:
        value = self._application.get_tools(
            self.profile,
            (operation_id,),
            include_output_schema=include_output_schema,
            model_surface=False,
        )
        return value["operations"][0]

    def execute(
        self,
        operation_id: str,
        schema_revision: str,
        arguments: dict[str, Any],
    ) -> dict[str, object]:
        call = ToolExecutionCall.from_dict(
            {
                "call_id": f"peer_{secrets.token_urlsafe(18)}",
                "operation_id": operation_id,
                "schema_revision": schema_revision,
                "authority": "direct",
                "arguments": arguments,
            }
        )
        return self._application.execute_tools(
            self.profile,
            (call,),
            # Operations that need a person's confirmation return ``input_required``.
            attended_authority=False,
            model_surface=False,
        )

    def job_status(self, job_ref: str) -> dict[str, object]:
        descriptor = self.operation("job.status.get", include_output_schema=False)
        return self.execute(
            "job.status.get",
            str(descriptor["schema_revision"]),
            {"job_ref": job_ref},
        )

    def job_cancel(self, job_ref: str, idempotency_key: str) -> dict[str, object]:
        descriptor = self.operation("job.cancel", include_output_schema=False)
        return self.execute(
            "job.cancel",
            str(descriptor["schema_revision"]),
            {"job_ref": job_ref, "idempotency_key": idempotency_key},
        )
