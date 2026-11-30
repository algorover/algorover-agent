"""Every diagnostic reference the Host hands out can be found in its log."""

from __future__ import annotations

import logging
from pathlib import Path
import unittest

from algorover_runtime_host.application.service import BindingFailure, BindingResult, EffectCertainty, _invoke_prepared
from algorover_runtime_host.contracts.operation import first_operation_registry
from algorover_runtime_host.logs import HostLogFormatter

LOGGER = "algorover_runtime_host.application.service"


def operation(operation_id: str):
    return next(op for op in first_operation_registry().payload.operations if op.id == operation_id)


class Raising:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def invoke(self, arguments):
        raise self.error


class HostLoggingTests(unittest.TestCase):
    def test_unexpected_binding_error_is_logged_with_its_diagnostic_reference(self) -> None:
        with self.assertLogs(LOGGER, "ERROR") as captured:
            outcome = _invoke_prepared("call-1", operation("runtime.status.get"), Raising(RuntimeError("boom")), {})
        diagnostic = outcome["failure"]["recovery"]["audit_id"]
        record = captured.records[0]
        self.assertEqual((record.diagnostic_id, record.operation_id), (diagnostic, "runtime.status.get"))
        self.assertIn("RuntimeError: boom", HostLogFormatter().format(record))

    def test_undeclared_failure_code_is_logged_with_its_diagnostic_reference(self) -> None:
        failure = BindingFailure("not_a_declared_code", EffectCertainty.KNOWN_NO_EFFECT, False, None)
        with self.assertLogs(LOGGER, "ERROR") as captured:
            outcome = _invoke_prepared("call-2", operation("runtime.status.get"), Raising(failure), {})
        self.assertEqual(outcome["failure"]["code"], "owner_failure_contract_violation")
        self.assertEqual(captured.records[0].diagnostic_id, outcome["failure"]["recovery"]["audit_id"])
        self.assertEqual(captured.records[0].code, "not_a_declared_code")

    def test_output_contract_violation_is_logged_with_its_diagnostic_reference(self) -> None:
        class Wrong:
            def invoke(self, arguments):
                return BindingResult.completed({"unexpected": True}, EffectCertainty.KNOWN_NO_EFFECT, retry_safe=True)

        with self.assertLogs(LOGGER, "ERROR") as captured:
            outcome = _invoke_prepared("call-3", operation("runtime.status.get"), Wrong(), {})
        self.assertEqual(outcome["failure"]["code"], "owner_output_contract_violation")
        self.assertEqual(captured.records[0].diagnostic_id, outcome["failure"]["recovery"]["audit_id"])

    def test_formatter_puts_the_reference_on_the_first_line(self) -> None:
        record = logging.LogRecord(LOGGER, logging.ERROR, __file__, 1, "operation binding failed", None, None)
        record.diagnostic_id, record.operation_id = "diag_" + "a" * 32, "strategy.install"
        first = HostLogFormatter().format(record).splitlines()[0]
        self.assertIn("diagnostic_id=diag_" + "a" * 32, first)
        self.assertIn("operation_id=strategy.install", first)

    def test_params_keep_the_exception_message(self) -> None:
        record = logging.LogRecord("algorover.services.inspection", logging.WARNING, __file__, 1,
                                   "credential check failed", None, None)
        record.event = "credentials.check_failed"
        record.result = "failed"
        message = "config mismatch: proxy url http://user:localpass@10.0.0.1:8080"
        record.params = {
            "venue": "BYBIT", "mode": "live", "returncode": 1, "error": "ValueError",
            "at": "environment.py:198:resolve_proxy_url", "detail": message,
        }
        text = HostLogFormatter().format(record)
        self.assertIn("event=credentials.check_failed", text)
        self.assertIn("result=failed", text)
        self.assertIn('"returncode":1', text)
        self.assertIn(message, text)

    def test_long_param_text_is_cut_and_odd_values_do_not_drop_the_line(self) -> None:
        record = logging.LogRecord("algorover.services.inspection", logging.WARNING, __file__, 1,
                                   "credential check failed", None, None)
        record.event = "credentials.check_failed"
        record.params = {"detail": "x" * 1200, "path": Path("/tmp/where"), "boom": RuntimeError("broke")}
        text = HostLogFormatter().format(record)
        self.assertIn("credential check failed", text)
        self.assertIn("event=credentials.check_failed", text)
        self.assertIn("x" * 1000 + "…", text)
        self.assertNotIn("x" * 1001, text)
        self.assertIn("/tmp/where", text)
        self.assertIn("broke", text)


if __name__ == "__main__":
    unittest.main()
