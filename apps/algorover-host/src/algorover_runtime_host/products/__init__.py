"""Product services loaded into the Host process (docs/architecture/design/02; ADR 0012).

This replaces the Worker: each product's operation table runs on the Host's request
threads. Product services never import NautilusTrader or installed strategy code
(``scripts/dev/check_product_boundaries.py`` checks the import closure, and loading
checks ``sys.modules`` again); everything that needs them runs in a subprocess --
strategy inspection, jobs, and the trading service.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import sys
from threading import BoundedSemaphore
from typing import Any, Mapping

from algorover_core.proxy import system_proxy_environment

from algorover_runtime_host.application.execution_context import current_request_id
from algorover_runtime_host.application.service import BindingFailure, BindingResult
from algorover_core.contracts.errors import ContractError
from algorover_runtime_host.contracts.operation import EffectCertainty, EffectClass, OperationDescriptor, RecoveryDirective
from algorover_core.contracts.runtime_manifest import RuntimeProfile

LOGGER = logging.getLogger(__name__)

# Modules that must never be imported by the Host process (design/02 section 4).
SUBPROCESS_ONLY_MODULES = ("nautilus_trader", "strategies")


def configure_process(*, state_roots: Mapping[RuntimeProfile, Path], environment: str, marketplace_origin: str,
                      auto_system_proxy: bool) -> None:
    """Process-wide product settings the Worker used to receive in its environment.

    Called once while the Host starts, before any request thread exists; product code
    reads these values but never writes the environment (decision D36).
    """
    if environment not in {"local", "production"}:
        raise ContractError("environment_invalid", "Host environment must be local or production")
    values = {
        "ALGOROVER_ENV": environment,
        "ALGOROVER_HOME": str(state_roots[RuntimeProfile.LIVE].resolve()),
        "ALGOROVER_MARKETPLACE_ORIGIN": marketplace_origin,
    }
    # Separate from ALGOROVER_PROXY_URL so an account-level setting still wins.
    values.update(system_proxy_environment(auto=auto_system_proxy))
    os.environ.update(values)


def load_products(profiles: tuple[RuntimeProfile, ...], *, state_roots: Mapping[RuntimeProfile, Path],
                  runtime_root: Path, runtime_id: str, capabilities: Mapping[str, bool],
                  prewarm: bool = True) -> dict[RuntimeProfile, Any]:
    """Each profile's operation table, with jobs that start in this Runtime's environment.
    ``prewarm`` starts the background adapter inspection (off for the install probe)."""
    from algorover_core.runtime_jobs import JobExecutor

    products: dict[RuntimeProfile, Any] = {}
    for profile in profiles:
        root = state_roots[profile].resolve()
        # One JobExecutor per product, with the job directory <state_root>/runtime-jobs; child processes use the
        # same Python as the Host, and the environment also carries the profile, the Runtime root directory and
        # MPLCONFIGDIR (used to draw backtest report charts).
        jobs = JobExecutor(root / "runtime-jobs", python=sys.executable,
                           environment={**os.environ, **task_environment(profile, root, runtime_root)})
        try:
            from algorover.runtime_operations import create_runtime_operations

            products[profile] = create_runtime_operations(root, runtime_id=runtime_id, capabilities=dict(capabilities),
                                                          jobs=jobs, prewarm=prewarm)
        except ImportError as error:
            raise ContractError("product_load_failed", f"{profile.value} product services cannot be loaded") from error
    # Boundary check: the Host process must not import nautilus_trader / strategies, so a backtest can only run in a child process.
    loaded = subprocess_only_modules()
    if loaded:
        raise ContractError("product_boundary_violation", f"Host imported subprocess-only modules: {', '.join(loaded[:5])}")
    return products


def task_environment(profile: RuntimeProfile, state_root: Path, runtime_root: Path) -> dict[str, str]:
    """What a product's job subprocesses need beyond the Host environment."""
    return {
        "ALGOROVER_RUNTIME_PROFILE": profile.value,
        "ALGOROVER_RUNTIME_ROOT": str(runtime_root.resolve()),
        # Keep Matplotlib (backtest reports) off Path.home(): it may be unset on Windows.
        "MPLCONFIGDIR": str(state_root / "cache" / "matplotlib"),
    }


def subprocess_only_modules() -> list[str]:
    return sorted(name for name in sys.modules
                  if any(name == module or name.startswith(module + ".") for module in SUBPROCESS_ONLY_MODULES))


@dataclass
class ProductLimits:
    """How many product calls may run at once (design/02 section 6); the rest wait briefly, then
    fail as ``owner_temporarily_unavailable`` before any work starts."""

    reads: BoundedSemaphore = field(default_factory=lambda: BoundedSemaphore(16))
    writes: BoundedSemaphore = field(default_factory=lambda: BoundedSemaphore(8))
    wait_seconds: float = 2.0


_BUSY = RecoveryDirective.from_dict({"kind": "retry_later", "minimum_delay_seconds": 1, "max_attempts": 3})
_READS = {EffectClass.READ_LOCAL, EffectClass.READ_REMOTE}


class ProductOperationBinding:
    """One product operation called in-process, with the failure mapping the Worker had."""

    def __init__(self, operations: Any, operation: OperationDescriptor, limits: ProductLimits) -> None:
        self.operations = operations
        self.operation = operation
        self.limits = limits

    def invoke(self, arguments: object) -> BindingResult:
        from algorover_core.failures import failure_request, new_diagnostic_id, new_request_id
        from algorover_core.runtime_operations import OwnerFailure, OwnerResult

        if not isinstance(arguments, dict):
            raise BindingFailure.known_no_effect("invalid_input", retry_safe=False,
                                                 recovery=RecoveryDirective.from_dict({"kind": "correct_input"}))
        read = self.operation.effect in _READS
        gate = self.limits.reads if read else self.limits.writes
        if not gate.acquire(timeout=self.limits.wait_seconds):
            raise BindingFailure.known_no_effect("owner_temporarily_unavailable", retry_safe=True, recovery=_BUSY)
        try:
            with failure_request(current_request_id() or new_request_id()):
                owner = self.operations.execute(self.operation.id, arguments)
            if not isinstance(owner, OwnerResult):
                raise TypeError("product owner returned the wrong type")
        except OwnerFailure as error:
            recovery = None if error.recovery is None else RecoveryDirective.from_dict(error.recovery)
            raise BindingFailure(error.code, EffectCertainty(error.effect), error.retry_safe, recovery,
                                 dict(error.parameters) or None) from error
        except Exception as error:
            diagnostic_id = new_diagnostic_id()
            LOGGER.exception("product operation failed", extra={
                "event": "product.operation.failed", "operation_id": self.operation.id,
                "request_id": current_request_id(), "diagnostic_id": diagnostic_id})
            if read:
                raise BindingFailure("owner_internal_failure", EffectCertainty.KNOWN_NO_EFFECT, False,
                                     RecoveryDirective.from_dict({"kind": "contact_support", "audit_id": diagnostic_id})) from error
            raise BindingFailure("owner_internal_failure", EffectCertainty.UNKNOWN, False, RecoveryDirective.from_dict(
                {"kind": "read_status", "reference_field": "job_ref", "audit_id": diagnostic_id})) from error
        finally:
            gate.release()
        if owner.status == "accepted":
            return BindingResult.accepted(str(owner.job_ref))
        return BindingResult.completed(owner.output, EffectCertainty(owner.effect), retry_safe=owner.retry_safe)
