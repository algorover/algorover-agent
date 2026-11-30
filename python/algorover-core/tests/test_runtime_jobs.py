"""Subprocess job executor (docs/architecture/design/10 section 6; 15 group G3)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from algorover_core.failures import is_failure_envelope
from algorover_core.runtime_jobs import JobExecutor, RuntimeJobError, TaskContext, TaskSpec, _progress

TESTS = Path(__file__).resolve().parent


def spec(task: str, kind: str = "backtest.start", **arguments) -> TaskSpec:
    return TaskSpec(kind=kind, module="job_tasks", task=task, arguments=arguments,
                    environment={"JOB_TEST_ACCOUNT": "acct"})


class JobExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runtime-jobs"
        self.environment = {**os.environ, "PYTHONPATH": os.pathsep.join(
            [str(TESTS), *filter(None, os.environ.get("PYTHONPATH", "").split(os.pathsep))])}

    def executor(self, **options) -> JobExecutor:
        return JobExecutor(self.root, environment=self.environment, **options)

    def wait(self, executor: JobExecutor, job_ref: str, states=("completed", "failed", "cancelled"),
             timeout: float = 20.0, owner_scope: str | None = None) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = executor.status(job_ref, owner_scope=owner_scope)
            if value["state"] in states:
                return value
            time.sleep(0.02)
        self.fail(f"job did not reach {states}: {executor.status(job_ref, owner_scope=owner_scope)}")

    def test_completed_task_returns_its_output_and_the_child_environment(self) -> None:
        executor = self.executor()
        started = executor.start(spec("echo", value=3), "echo-key-000000001", owner_scope="owner-a")
        done = self.wait(executor, started.job_ref, owner_scope="owner-a")
        self.assertEqual(done["state"], "completed")
        self.assertEqual(done["result"], {"echo": {"value": 3}, "account": "acct"})
        # A finished job is 100%; its last stage and byte counts stay visible.
        self.assertEqual(done["progress"], {"completed_units": 2, "total_units": 2, "stage": "downloading_package",
                                            "parameters": {"done": 1, "total": 2},
                                            "downloaded_bytes": 5, "total_bytes": 10})
        with self.assertRaises(RuntimeJobError) as hidden:
            executor.status(started.job_ref, owner_scope="owner-b")
        self.assertEqual(hidden.exception.code, "job_not_found")

    def test_idempotency_reuses_the_job_and_rejects_another_kind(self) -> None:
        executor = self.executor()
        first = executor.start(spec("echo"), "same-key-000000001")
        again = executor.start(spec("echo"), "same-key-000000001")
        self.assertEqual((again.job_ref, again.reused), (first.job_ref, True))
        with self.assertRaises(RuntimeJobError) as conflict:
            executor.start(spec("echo", kind="data.prepare"), "same-key-000000001")
        self.assertEqual(conflict.exception.code, "idempotency_conflict")
        self.wait(executor, first.job_ref)

    def test_classified_and_unexpected_failures(self) -> None:
        executor = self.executor()
        failed_ref = executor.start(spec("fail"), "fail-key-000000001").job_ref
        failed = self.wait(executor, failed_ref)
        self.assertEqual((failed["failure"]["code"], failed["failure"]["retry"]["safe"]), ("demo_failed", True))
        # The code reaches the caller; the cause stays in the job's output log for diagnosis.
        self.assertNotIn("the classified cause", json.dumps(failed))
        self.assertIn("ValueError: the classified cause", (self.root / failed_ref / "output.log").read_text())
        self.assertEqual(failed["failure"]["parameters"], {"used": 20, "limit": 20})
        self.assertTrue(is_failure_envelope(failed["failure"]))
        crashed_ref = executor.start(spec("crash"), "crash-key-00000001").job_ref
        crashed = self.wait(executor, crashed_ref)
        self.assertEqual(crashed["failure"]["code"], "owner_internal_failure")
        self.assertNotIn("secret-token", json.dumps(crashed))
        self.assertIn("secret-token", (self.root / crashed_ref / "output.log").read_text())

    def test_lost_process_is_reported_without_blocking_later_work(self) -> None:
        executor = self.executor()
        lost = self.wait(executor, executor.start(spec("die"), "die-key-000000001").job_ref)
        self.assertEqual((lost["state"], lost["failure"]["code"]), ("failed", "task_process_lost"))
        self.assertEqual(self.wait(executor, executor.start(spec("echo"), "after-key-0000001").job_ref)["state"],
                         "completed")

    def test_cancel_terminates_and_escalates(self) -> None:
        executor = self.executor(cancel_grace=0.5)
        release = self.root.parent / "never"
        started = executor.start(spec("wait", release=str(release)), "wait-key-000000001")
        self.wait(executor, started.job_ref, states=("running",))
        cancelling = executor.cancel(started.job_ref, "cancel-key-00000001")
        self.assertIn(cancelling["state"], {"cancelling", "cancelled"})
        self.assertEqual(self.wait(executor, started.job_ref)["state"], "cancelled")
        with self.assertRaises(RuntimeJobError):
            executor.cancel(started.job_ref, "other-cancel-key-01")
        stubborn = executor.start(spec("ignore_term"), "stubborn-key-00001")
        self.wait(executor, stubborn.job_ref, states=("running",))
        executor.cancel(stubborn.job_ref, "cancel-key-00000002")
        self.assertEqual(self.wait(executor, stubborn.job_ref, timeout=10)["state"], "cancelled")

    def test_exclusive_kinds_admit_one_active_job(self) -> None:
        executor = self.executor()
        release = self.root.parent / "release"
        running = executor.start(spec("wait", release=str(release)), "wait-key-000000002")
        with self.assertRaises(RuntimeJobError) as conflict:
            executor.start(spec("echo"), "echo-key-000000002", exclusive_kinds=("backtest.start",))
        self.assertEqual(conflict.exception.code, "job_conflict")
        release.touch()
        self.wait(executor, running.job_ref)
        executor.start(spec("echo"), "echo-key-000000002", exclusive_kinds=("backtest.start",))

    def test_a_new_executor_observes_jobs_started_by_a_previous_one(self) -> None:
        """G3: the task keeps running across a Host restart and is observed afterwards."""
        release = self.root.parent / "release-g3"
        first = self.executor()
        started = first.start(spec("wait", release=str(release)), "restart-key-000001")
        self.wait(first, started.job_ref, states=("running",))
        del first
        second = self.executor()
        self.assertEqual(second.status(started.job_ref)["state"], "running")
        release.touch()
        self.assertEqual(self.wait(second, started.job_ref)["result"], {"released": True})

    def test_active_lists_unfinished_work_of_every_owner(self) -> None:
        """What an upgrade waits for: running work, never a task that is already gone."""
        from algorover_core.trading.locks import FileLock

        executor = self.executor()
        release = self.root.parent / "release-active"
        running = executor.start(spec("wait", release=str(release)), "active-key-0000001", owner_scope="owner-a")
        self.wait(executor, running.job_ref, states=("running",), owner_scope="owner-a")
        lost = self.wait(executor, executor.start(spec("die"), "active-key-0000002").job_ref)
        self.assertEqual(lost["state"], "failed")
        foreign = self.root / "job_foreignrunningxxxxxxxxxxx"
        foreign.mkdir()
        (self.root / f"{foreign.name}.json").write_text(json.dumps({"schema": "algorover-product-job-v2"}))
        lease = FileLock(foreign / "lease.lock")
        self.assertTrue(lease.acquire())
        try:
            self.assertEqual(executor.active(), sorted([running.job_ref, foreign.name]))
        finally:
            lease.release()
        self.assertEqual(executor.active(), [running.job_ref])
        release.touch()
        self.wait(executor, running.job_ref, owner_scope="owner-a")
        self.assertEqual(executor.active(), [])

    def test_retention_keeps_recent_terminal_jobs_and_ignores_other_versions(self) -> None:
        executor = self.executor(retention_count=2)
        refs = [executor.start(spec("echo"), f"retain-key-{index:07d}").job_ref for index in range(3)]
        for job_ref in refs:
            self.wait(executor, job_ref)
        foreign = self.root / "job_foreignrecordxxxxxxxxxxxx.json"
        foreign.write_text(json.dumps({"schema": "algorover-product-job-v2", "job_ref": foreign.stem}))
        executor.start(spec("echo"), "retain-key-9999999")
        remaining = {path.stem for path in self.root.glob("job_*.json")}
        self.assertNotIn(refs[0], remaining)
        self.assertTrue({refs[1], refs[2]} <= remaining)
        with self.assertRaises(RuntimeJobError) as missing:
            executor.status(foreign.stem)
        self.assertEqual(missing.exception.code, "job_not_found")

    def test_progress_carries_a_stage_code_and_bytes_and_rejects_anything_else(self) -> None:
        directory = Path(tempfile.mkdtemp(dir=self.root.parent))
        context = TaskContext(directory)
        context.progress(0, 3, stage="preparing_data", message_parameters={"instrument": "BTCUSDT-PERP.BINANCE"})
        self.assertEqual(json.loads((directory / "progress.json").read_text()),
                         {"completed_units": 0, "total_units": 3, "stage": "preparing_data",
                          "parameters": {"instrument": "BTCUSDT-PERP.BINANCE"}})
        for invalid in ({"stage": "Downloading 3/12"}, {"message_parameters": {"text": "x" * 65}},
                        {"message_parameters": {"list": [1]}}, {"downloaded_bytes": -1}, {"total_bytes": 1.5}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                context.progress(1, 3, **invalid)
        # A progress file the executor cannot trust is ignored, not shown.
        (directory / "progress.json").write_text(json.dumps({"completed_units": 1, "total_units": 3,
                                                             "stage": "free text"}))
        self.assertIsNone(_progress(json.loads((directory / "progress.json").read_text())))

    def test_invalid_inputs(self) -> None:
        executor = self.executor()
        for arguments, code in (((spec("echo", kind="Bad Kind"), "valid-key-0000001"), "job_kind_invalid"),
                                ((spec("echo"), "short"), "idempotency_key_invalid")):
            with self.subTest(code=code), self.assertRaises(RuntimeJobError) as error:
                executor.start(*arguments)
            self.assertEqual(error.exception.code, code)
        with self.assertRaises(RuntimeJobError) as missing:
            executor.status("job_notarealjobreference000")
        self.assertEqual(missing.exception.code, "job_not_found")


if __name__ == "__main__":
    unittest.main()
