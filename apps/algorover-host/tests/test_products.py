"""Product services in the Host process (docs/architecture/design/02; ADR 0012)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import BoundedSemaphore, Event, Thread
import unittest

from algorover_core.runtime_operations import OwnerFailure, OwnerResult
from algorover_runtime_host.application.service import BindingFailure
from algorover_runtime_host.contracts.operation import EffectCertainty, first_operation_registry
from algorover_runtime_host.products import ProductLimits, ProductOperationBinding

RUNTIME_ID = "sha256:" + "5" * 64
REGISTRY = {operation.id: operation for operation in first_operation_registry().payload.operations}


class Operations:
    def __init__(self, answer) -> None:
        self.answer = answer
        self.calls: list[tuple[str, dict]] = []

    def execute(self, operation_id, arguments):
        self.calls.append((operation_id, arguments))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer(arguments) if callable(self.answer) else self.answer


def binding(answer, operation_id="strategy.installed.list", limits=None):
    operations = Operations(answer)
    return ProductOperationBinding(operations, REGISTRY[operation_id], limits or ProductLimits()), operations


class ProductBindingTests(unittest.TestCase):
    def test_owner_results_become_binding_results(self) -> None:
        owner, calls = binding(OwnerResult.read({"strategies": []}))
        result = owner.invoke({"limit": 5})
        self.assertEqual((result.status, result.output, result.effect), ("completed", {"strategies": []}, EffectCertainty.KNOWN_NO_EFFECT))
        self.assertEqual(calls.calls, [("strategy.installed.list", {"limit": 5})])
        accepted, _ = binding(OwnerResult.accepted("job_abcdefghijklmnopqrst"), "backtest.run.start")
        self.assertEqual((accepted.invoke({}).status, accepted.invoke({}).job_ref), ("accepted", "job_abcdefghijklmnopqrst"))

    def test_declared_failures_keep_their_code_and_effect(self) -> None:
        owner, _ = binding(OwnerFailure("strategy_in_use"), "strategy.uninstall")
        with self.assertRaises(BindingFailure) as failed:
            owner.invoke({"strategy": "alpha"})
        self.assertEqual((failed.exception.code, failed.exception.effect), ("strategy_in_use", EffectCertainty.KNOWN_NO_EFFECT))
        self.assertIsNone(failed.exception.parameters)

    def test_declared_failures_keep_the_owners_parameters(self) -> None:
        owner, _ = binding(OwnerFailure("network_proxy_unreachable", retry_safe=True,
                                        parameters={"stage": "tls_handshake", "attempts": 3}), "network.proxy.set")
        with self.assertRaises(BindingFailure) as failed:
            owner.invoke({"enabled": True})
        self.assertEqual(failed.exception.parameters, {"stage": "tls_handshake", "attempts": 3})

    def test_unexpected_errors_are_internal_failures_with_a_diagnostic_reference(self) -> None:
        for operation_id, effect, kind in (("strategy.installed.list", EffectCertainty.KNOWN_NO_EFFECT, "contact_support"),
                                           ("credentials.save", EffectCertainty.UNKNOWN, "read_status")):
            with self.subTest(operation=operation_id):
                owner, _ = binding(RuntimeError("secret detail"), operation_id)
                with self.assertLogs("algorover_runtime_host.products", level="ERROR") as logs, \
                        self.assertRaises(BindingFailure) as failed:
                    owner.invoke({})
                self.assertEqual((failed.exception.code, failed.exception.effect), ("owner_internal_failure", effect))
                self.assertEqual(failed.exception.recovery.kind, kind)
                self.assertIn(failed.exception.recovery.audit_id, "\n".join(logs.output) + str(logs.records[0].__dict__))

    def test_a_full_host_rejects_more_work_before_it_starts(self) -> None:
        limits = ProductLimits(reads=BoundedSemaphore(1), writes=BoundedSemaphore(1), wait_seconds=0.05)
        release, entered = Event(), Event()

        def slow(arguments):
            entered.set()
            release.wait(5)
            return OwnerResult.read({"strategies": []})

        first, _ = binding(slow, limits=limits)
        second, calls = binding(OwnerResult.read({"strategies": []}), limits=limits)
        thread = Thread(target=first.invoke, args=({},))
        thread.start()
        self.assertTrue(entered.wait(5))
        with self.assertRaises(BindingFailure) as busy:
            second.invoke({})
        self.assertEqual((busy.exception.code, busy.exception.retry_safe), ("owner_temporarily_unavailable", True))
        self.assertEqual(calls.calls, [])
        release.set()
        thread.join(5)
        self.assertEqual(second.invoke({}).status, "completed")  # the slot is free again


class InProcessProductTests(unittest.TestCase):
    def test_the_product_loads_into_the_host_process_without_subprocess_only_code(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = f"""
import json, os, sys
from pathlib import Path
from algorover_runtime_host.contracts.operation import first_operation_registry
from algorover_core.contracts.runtime_manifest import RuntimeProfile
from algorover_runtime_host.products import ProductLimits, ProductOperationBinding, configure_process, load_products, subprocess_only_modules
roots = {{RuntimeProfile.LIVE: Path({str(root / 'live')!r})}}
for path in roots.values(): path.mkdir()
configure_process(state_roots=roots, environment="production", marketplace_origin="https://algorover.invalid", auto_system_proxy=False)
products = load_products((RuntimeProfile.LIVE,), state_roots=roots, runtime_root=Path({str(root)!r}),
                         runtime_id={RUNTIME_ID!r}, capabilities={{"nautilus": True}}, prewarm=False)
registry = {{item.id: item for item in first_operation_registry().payload.operations}}
limits = ProductLimits()
out = {{}}
for profile, operation_id, arguments in ((RuntimeProfile.LIVE, "runtime.status.get", {{}}),
                                         (RuntimeProfile.LIVE, "strategy.installed.list", {{"limit": 5}})):
    result = ProductOperationBinding(products[profile], registry[operation_id], limits).invoke(arguments)
    out[f"{{profile.value}}:{{operation_id}}"] = result.output
out["jobs_env"] = products[RuntimeProfile.LIVE].jobs.environment["ALGOROVER_RUNTIME_PROFILE"]
out["home"] = os.environ["ALGOROVER_HOME"]
out["loaded"] = subprocess_only_modules()
print(json.dumps(out))
"""
            completed = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=os.environ, timeout=120)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            result = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertEqual(result["loaded"], [])
        self.assertEqual(result["live:runtime.status.get"]["profile"], "live")
        self.assertEqual(result["live:runtime.status.get"]["runtime_id"], RUNTIME_ID)
        self.assertEqual(result["live:strategy.installed.list"], {"strategies": []})
        self.assertEqual(result["jobs_env"], "live")
        self.assertEqual(result["home"], str((root / "live").resolve()))


if __name__ == "__main__":
    unittest.main()
