from threading import Event, Thread
import unittest

from algorover_runtime_host.admission import AdmittedBinding, MaintenanceAdmission
from algorover_runtime_host.application.service import BindingFailure


class AdmissionTests(unittest.TestCase):
    def test_quiesce_rejects_writes_but_keeps_read_and_stop_available(self):
        gate = MaintenanceAdmission([])
        self.assertEqual(gate.control("quiesce"), {"maintenance": True, "blockers": []})
        with self.assertRaises(BindingFailure) as failure, gate.enter(allowed=False):
            self.fail("write admitted")
        self.assertEqual(failure.exception.code, "runtime_maintenance")
        with gate.enter(allowed=True):
            pass
        gate.control("resume")
        with gate.enter(allowed=False):
            pass

    def test_quiesce_waits_for_already_admitted_operation(self):
        gate = MaintenanceAdmission([])
        entered, release, completed = Event(), Event(), Event()

        def operation():
            with gate.enter(allowed=False):
                entered.set()
                release.wait(2)

        worker = Thread(target=operation)
        worker.start()
        self.assertTrue(entered.wait(1))
        waiter = Thread(target=lambda: (gate.control("quiesce"), completed.set()))
        waiter.start()
        try:
            self.assertFalse(completed.wait(0.05))
            release.set()
            self.assertTrue(completed.wait(1))
        finally:
            release.set()
            worker.join(2)
            waiter.join(2)

    def test_unfinished_jobs_and_unreadable_job_store_block_upgrade(self):
        def unreadable():
            raise OSError("job store")

        gate = MaintenanceAdmission([lambda: ["job_abcdefghijklmnopqrst"], lambda: []])
        self.assertEqual(gate.control("quiesce")["blockers"], [{"job_ref": "job_abcdefghijklmnopqrst", "code": "job_active"}])
        gate = MaintenanceAdmission([unreadable])
        self.assertEqual(gate.control("quiesce")["blockers"], [{"code": "job_store_invalid"}])

    def test_failed_binding_releases_inflight_count(self):
        class Owner:
            def invoke(self, arguments):
                raise ValueError("fixture")
        gate = MaintenanceAdmission([])
        with self.assertRaises(ValueError):
            AdmittedBinding(Owner(), gate, allowed=False).invoke({})
        self.assertEqual(gate.control("quiesce")["blockers"], [])

    def test_declared_failure_passes_through_the_gate_unchanged(self):
        """A product's declared failure keeps its code through the context manager
        (a frozen exception made every such failure an internal one)."""
        class Owner:
            def invoke(self, arguments):
                raise BindingFailure.known_no_effect("strategy_not_installed", retry_safe=False, recovery=None)
        with self.assertRaises(BindingFailure) as failure:
            AdmittedBinding(Owner(), MaintenanceAdmission([]), allowed=False).invoke({})
        self.assertEqual(failure.exception.code, "strategy_not_installed")

