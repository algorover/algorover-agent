"""Product jobs (backtests, data preparation, installs) run as subprocesses.

docs/architecture/design/10-host-gateway.md section 6, decision D21. The product service
describes the work as a ``TaskSpec``; this module starts ``python -m <module> <task>
--job <directory>`` in its own session and keeps the durable record. Everything the
executor knows is on disk, so any later instance (after a Host restart)
observes the same jobs:

* ``<root>/<job_ref>.json`` -- the job record (``algorover-job-v3``);
* ``<root>/<job_ref>/spec.json`` -- what to run, written before the process starts;
* ``<root>/<job_ref>/lease.lock`` -- held by the task process while it runs. Liveness is
  judged only by this lock, never by process ids;
* ``<root>/<job_ref>/progress.json`` / ``result.json`` -- written by the task process;
* ``<root>/<job_ref>/cancel`` -- a cancellation request, followed by SIGTERM to the
  task's process group and a kill after ``cancel_grace`` seconds;
* ``<root>/<job_ref>/output.log`` -- the task's stdout/stderr, never returned to callers; Live's
  failure diagnosis quotes only scrubbed problem lines from its end.

State is derived when a job is read: a result file ends the job; a held lease means
running; a released lease without a result is ``failed(task_process_lost)``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from threading import Lock, Thread, Timer
from typing import Any, Callable, Mapping

from algorover_core.failures import current_request_id, failure_envelope, new_request_id
from algorover_core.trading.locks import FileLock, lock_is_free


LOGGER = logging.getLogger(__name__)
SCHEMA = "algorover-job-v3"
_JOB_REF = re.compile(r"^job_[A-Za-z0-9_-]{20,128}$")
_ACTIVE = {"queued", "running", "cancelling"}
_TERMINAL = {"completed", "failed", "cancelled"}
_RECORD_FIELDS = {
    "schema", "job_ref", "kind", "idempotency_digest", "owner_scope", "request_id", "state", "progress", "failure",
    "result", "cancel_requested_at", "cancel_idempotency_digest", "process_group", "created_at", "updated_at",
}


class RuntimeJobError(RuntimeError):
    def __init__(self, code: str, *, retry_safe: bool = False, parameters: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.retry_safe = retry_safe
        self.parameters = dict(parameters or {})


@dataclass(frozen=True)
class StartedJob:
    job_ref: str
    state: str
    reused: bool


@dataclass(frozen=True)
class TaskSpec:
    """One job: ``python -m <module> <task> --job <directory>`` with ``arguments`` in its spec."""

    kind: str
    module: str
    task: str
    arguments: Mapping[str, Any]
    environment: Mapping[str, str] = field(default_factory=dict)


class JobExecutor:
    """Durable, idempotent job records whose work runs in task subprocesses."""

    def __init__(self, root: Path, *, python: str | None = None, environment: Mapping[str, str] | None = None,
                 cancel_grace: float = 10.0, start_grace: float = 60.0, retention_days: int = 30,
                 retention_count: int = 200) -> None:
        self.root = root
        self.python = python or sys.executable
        self.environment = environment
        self.cancel_grace = cancel_grace
        self.start_grace = start_grace
        self.retention = timedelta(days=retention_days)
        self.retention_count = retention_count
        self._lock = Lock()
        self._exited: set[str] = set()
        if root.exists() and (root.is_symlink() or not root.is_dir()):
            raise RuntimeJobError("job_store_invalid")
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.name != "nt":
            root.chmod(0o700)

    # -- operations -------------------------------------------------------------------

    def start(self, spec: TaskSpec, idempotency_key: str, *, owner_scope: str | None = None,
              exclusive_kinds: tuple[str, ...] = ()) -> StartedJob:
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", spec.kind) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", spec.task):
            raise RuntimeJobError("job_kind_invalid")
        if owner_scope is not None and (not isinstance(owner_scope, str) or not 1 <= len(owner_scope) <= 256
                                        or not owner_scope.isascii()):
            raise RuntimeJobError("job_owner_scope_invalid")
        key_digest = _key_digest(idempotency_key)
        with self._lock:
            records = [self._observe(record) for record in self._records()]
            existing = [record for record in records
                        if record["idempotency_digest"] == key_digest and record["owner_scope"] == owner_scope]
            if len(existing) > 1:
                raise RuntimeJobError("job_store_corrupt")
            if existing:
                if existing[0]["kind"] != spec.kind:
                    raise RuntimeJobError("idempotency_conflict")
                return StartedJob(existing[0]["job_ref"], existing[0]["state"], True)
            if exclusive_kinds and any(record["owner_scope"] == owner_scope and record["kind"] in exclusive_kinds
                                       and record["state"] in _ACTIVE for record in records):
                raise RuntimeJobError("job_conflict")
            self._prune(records)
            job_ref = f"job_{secrets.token_urlsafe(24)}"
            directory = self.root / job_ref
            directory.mkdir(mode=0o700)
            _write_json(directory / "spec.json", {"kind": spec.kind, "task": spec.task,
                                                  "arguments": dict(spec.arguments)})
            now = _now()
            record = {
                "schema": SCHEMA, "job_ref": job_ref, "kind": spec.kind, "idempotency_digest": key_digest,
                "owner_scope": owner_scope, "request_id": current_request_id() or new_request_id(),
                "state": "queued", "progress": {"completed_units": 0, "total_units": 1}, "failure": None,
                "result": None, "cancel_requested_at": None, "cancel_idempotency_digest": None,
                "process_group": None, "created_at": now, "updated_at": now,
            }
            self._write(record)
            try:
                process = self._spawn(spec, directory)
            except OSError:
                self._finish(record, "failed", failure=self._failure(record, "task_start_failed", retry_safe=True))
                return StartedJob(job_ref, "failed", False)
            record["process_group"] = process.pid
            self._write(record)
            Thread(target=self._reap, args=(job_ref, process), name=f"algorover-job-{spec.kind}", daemon=True).start()
            return StartedJob(job_ref, "queued", False)

    def status(self, job_ref: str, *, owner_scope: str | None = None) -> dict[str, Any]:
        with self._lock:
            record = self._read(job_ref)
            _require_owner_scope(record, owner_scope)
            return _public(self._observe(record))

    def list(self, *, owner_scope: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Jobs visible to ``owner_scope``, newest first, with their kind and creation time."""
        with self._lock:
            records = [self._observe(record) for record in self._records()
                       if record["owner_scope"] in (None, owner_scope)]
        records.sort(key=lambda record: record["created_at"], reverse=True)
        return [{**_public(record), "kind": record["kind"], "created_at": record["created_at"]}
                for record in records[:max(1, min(limit, 200))]]

    def active(self) -> list[str]:
        """Unfinished jobs of every owner; the upgrade maintenance gate reports them (design/11 section 3).

        A job directory whose record this executor cannot read still counts while its
        task holds the lease, so a record of another version never hides running work.
        """
        with self._lock:
            records = [self._observe(record) for record in self._records()]
        refs = {record["job_ref"] for record in records if record["state"] not in _TERMINAL}
        known = {record["job_ref"] for record in records}
        for directory in self.root.iterdir():
            if (_JOB_REF.fullmatch(directory.name) and directory.name not in known and not directory.is_symlink()
                    and (directory / "lease.lock").is_file() and not lock_is_free(directory / "lease.lock")):
                refs.add(directory.name)
        return sorted(refs)

    def cancel(self, job_ref: str, idempotency_key: str, *, owner_scope: str | None = None) -> dict[str, Any]:
        cancel_digest = _key_digest(idempotency_key)
        with self._lock:
            record = self._read(job_ref)
            _require_owner_scope(record, owner_scope)
            record = self._observe(record)
            existing = record["cancel_idempotency_digest"]
            if existing is not None and existing != cancel_digest:
                raise RuntimeJobError("idempotency_conflict")
            if record["state"] in _TERMINAL or existing is not None:
                return _public(record)
            (self.root / job_ref / "cancel").write_text(_now(), encoding="utf-8")
            record.update(state="cancelling", cancel_requested_at=_now(), cancel_idempotency_digest=cancel_digest,
                          updated_at=_now())
            self._write(record)
            self._signal(record, force=False)
            timer = Timer(self.cancel_grace, self._escalate, args=(job_ref,))
            timer.daemon = True
            timer.start()
            return _public(record)

    # -- observation --------------------------------------------------------------------

    def _observe(self, record: dict[str, Any]) -> dict[str, Any]:
        """Bring an unfinished record up to date from the task's files and lease."""
        if record["state"] in _TERMINAL:
            return record
        directory = self.root / record["job_ref"]
        result = _read_json(directory / "result.json")
        if result is None:
            if not lock_is_free(directory / "lease.lock"):
                self._update_running(record, directory)
                return record
            result = _read_json(directory / "result.json")  # finished between the two checks
        if result is not None:
            return self._finish_from_result(record, result)
        started = (directory / "progress.json").exists()
        exited = record["job_ref"] in self._exited
        if not started and not exited and _age(record["created_at"]) < self.start_grace:
            return record  # the task process has not taken its lease yet
        if record["cancel_requested_at"] is not None:
            return self._finish(record, "cancelled")
        return self._finish(record, "failed", failure=self._failure(record, "task_process_lost", retry_safe=True,
                                                                     effect="unknown"))

    def _update_running(self, record: dict[str, Any], directory: Path) -> None:
        progress = _progress(_read_json(directory / "progress.json"))
        changed = False
        if record["state"] == "queued":
            record["state"] = "running"
            changed = True
        if progress is not None and progress != record["progress"]:
            record["progress"] = progress
            changed = True
        if changed:
            record["updated_at"] = _now()
            self._write(record)
        if record["cancel_requested_at"] is not None and _age(record["cancel_requested_at"]) >= self.cancel_grace:
            self._signal(record, force=True)

    def _finish_from_result(self, record: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        status = result.get("status")
        if record["cancel_requested_at"] is not None and status != "completed":
            return self._finish(record, "cancelled")
        if status == "completed" and isinstance(result.get("output"), dict):
            return self._finish(record, "completed", result=result["output"])
        failure = result.get("failure") if isinstance(result.get("failure"), dict) else {}
        code = failure.get("code")
        code = code if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,64}", code) else "task_result_invalid"
        return self._finish(record, "failed", failure=self._failure(record, code,
                                                                     retry_safe=failure.get("retry_safe") is True,
                                                                     parameters=_parameters(failure.get("parameters"))))

    def _finish(self, record: dict[str, Any], state: str, *, result: dict[str, Any] | None = None,
                failure: dict[str, Any] | None = None) -> dict[str, Any]:
        record.update(state=state, result=result, failure=failure, updated_at=_now())
        if state == "completed":
            reported = _progress(_read_json(self.root / record["job_ref"] / "progress.json")) or record["progress"]
            total = reported["total_units"]
            # A finished job is 100%; its last stage and byte counts stay visible.
            record["progress"] = {**reported, "completed_units": total, "total_units": total}
        self._write(record)
        return record

    @staticmethod
    def _failure(record: dict[str, Any], code: str, *, retry_safe: bool, effect: str = "known_no_effect",
                 parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        return failure_envelope(code, owner="product-job", phase="job_execute", effect=effect, retry_safe=retry_safe,
                                recovery={"kind": "contact_support"} if code == "owner_internal_failure" else None,
                                request_id=record["request_id"], parameters=parameters)

    # -- processes ----------------------------------------------------------------------

    def _spawn(self, spec: TaskSpec, directory: Path) -> subprocess.Popen:
        environment = child_environment({**(os.environ if self.environment is None else self.environment),
                                         **dict(spec.environment)})
        environment.pop("ALGOROVER_PLUGIN_STATE_ROOT", None)
        options: dict[str, Any] = {}
        if os.name == "nt":  # pragma: no cover - exercised on Windows hosts
            options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            options["start_new_session"] = True
        with open(directory / "output.log", "ab") as output:
            return subprocess.Popen([self.python, "-B", "-m", spec.module, spec.task, "--job", str(directory)],
                                    cwd=self.root, env=environment, stdin=subprocess.DEVNULL, stdout=output,
                                    stderr=subprocess.STDOUT, **options)

    def _reap(self, job_ref: str, process: subprocess.Popen) -> None:
        process.wait()
        with self._lock:
            self._exited.add(job_ref)

    def _escalate(self, job_ref: str) -> None:
        with self._lock:
            try:
                self._observe(self._read(job_ref))
            except RuntimeJobError:
                pass

    def _signal(self, record: dict[str, Any], *, force: bool) -> None:
        """Stop the task's process group, only while its lease proves it is still running."""
        group = record.get("process_group")
        if not isinstance(group, int) or lock_is_free(self.root / record["job_ref"] / "lease.lock"):
            return
        try:
            if os.name == "nt":  # pragma: no cover - exercised on Windows hosts
                subprocess.run(["taskkill", "/PID", str(group), "/T", *(["/F"] if force else [])],
                               capture_output=True, timeout=10, check=False)
            else:
                os.killpg(group, signal.SIGKILL if force else signal.SIGTERM)
        except (OSError, subprocess.SubprocessError):
            pass

    # -- storage ------------------------------------------------------------------------

    def _records(self) -> list[dict[str, Any]]:
        records = []
        for path in sorted(self.root.glob("job_*.json")):
            try:
                records.append(self._read_path(path))
            except RuntimeJobError:
                continue  # a record of another version is invisible to this executor
        return records

    def _prune(self, records: list[dict[str, Any]]) -> None:
        finished = sorted((record for record in records if record["state"] in _TERMINAL),
                          key=lambda record: record["updated_at"], reverse=True)
        cutoff = datetime.now(timezone.utc) - self.retention
        for index, record in enumerate(finished):
            if index >= self.retention_count or _parse_time(record["updated_at"]) < cutoff:
                (self.root / f"{record['job_ref']}.json").unlink(missing_ok=True)
                shutil.rmtree(self.root / record["job_ref"], ignore_errors=True)

    def _read(self, job_ref: str) -> dict[str, Any]:
        if not _JOB_REF.fullmatch(job_ref):
            raise RuntimeJobError("job_not_found")
        path = self.root / f"{job_ref}.json"
        if path.is_symlink() or not path.is_file():
            raise RuntimeJobError("job_not_found")
        try:
            return self._read_path(path)
        except RuntimeJobError as error:
            raise RuntimeJobError("job_not_found") from error

    @staticmethod
    def _read_path(path: Path) -> dict[str, Any]:
        value = _read_json(path)
        if (value is None or value.get("schema") != SCHEMA or set(value) != _RECORD_FIELDS
                or path.name != f"{value.get('job_ref')}.json" or value.get("state") not in _ACTIVE | _TERMINAL):
            raise RuntimeJobError("job_store_corrupt")
        return value

    def _write(self, record: dict[str, Any]) -> None:
        _write_json(self.root / f"{record['job_ref']}.json", record)


# -- task side ---------------------------------------------------------------------------

class TaskFailure(Exception):
    """A classified task failure: its code is returned to the caller."""

    def __init__(self, code: str, *, retry_safe: bool = False, parameters: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.retry_safe = retry_safe
        self.parameters = dict(parameters or {})


class TaskContext:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def progress(self, completed: int, total: int, *, stage: str | None = None,
                 message_parameters: dict[str, Any] | None = None, downloaded_bytes: int | None = None,
                 total_bytes: int | None = None) -> None:
        """Report progress: units done of ``total``, the current ``stage`` (a stable code the
        page translates, never free text) with its parameters, and bytes of a download."""
        value: dict[str, Any] = {"completed_units": completed, "total_units": total}
        if stage is not None:
            value["stage"] = stage
        if message_parameters:
            value["parameters"] = dict(message_parameters)
        if downloaded_bytes is not None:
            value["downloaded_bytes"] = downloaded_bytes
        if total_bytes is not None:
            value["total_bytes"] = total_bytes
        if _progress(value) != value:
            raise ValueError("progress is invalid")
        _write_json(self.directory / "progress.json", value)

    def cancelled(self) -> bool:
        return (self.directory / "cancel").exists()


TaskHandler = Callable[[dict[str, Any], TaskContext], dict[str, Any]]


def run_task(argv: list[str], handlers: Mapping[str, TaskHandler]) -> int:
    """Body of a task subprocess ``<task> --job <directory>``: runs the handler, writes ``result.json``."""
    if len(argv) != 3 or argv[1] != "--job" or argv[0] not in handlers:
        print("usage: <task> --job <directory>", file=sys.stderr)
        return 2
    directory = Path(argv[2])
    lease = FileLock(directory / "lease.lock")
    # A status check probes the lease by taking it for an instant; retry briefly.
    deadline = time.monotonic() + 5.0
    while not lease.acquire():
        if time.monotonic() > deadline:
            return 3  # another process already runs this job
        time.sleep(0.05)
    context = TaskContext(directory)
    try:
        context.progress(0, 1)
        if os.name != "nt":
            signal.signal(signal.SIGTERM, _terminated)
        spec = json.loads((directory / "spec.json").read_text(encoding="utf-8"))
        try:
            output = handlers[argv[0]](dict(spec["arguments"]), context)
            if not isinstance(output, dict):
                raise TypeError("task output must be an object")
            result: dict[str, Any] = {"status": "completed", "output": output}
        except TaskFailure as error:
            if error.__cause__ is not None:
                # The code is what the user sees; why it happened stays in the job's
                # local output log for diagnosis (the classified cause, not just the code).
                import traceback

                traceback.print_exception(error.__cause__, file=sys.stderr)
            result = {"status": "failed", "failure": {"code": error.code, "retry_safe": error.retry_safe,
                                                      "parameters": error.parameters}}
        except _Terminated:
            result = {"status": "cancelled"}
        except Exception:  # the traceback stays in the job's local output log
            import traceback

            traceback.print_exc()
            result = {"status": "failed", "failure": {"code": "owner_internal_failure", "retry_safe": False}}
        _write_json(directory / "result.json", result)
        return 0
    finally:
        lease.release()


class _Terminated(BaseException):
    pass


def _terminated(signum, frame) -> None:
    raise _Terminated()


# -- helpers -----------------------------------------------------------------------------

def child_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """``environment`` for a child started in another working directory: relative
    ``PYTHONPATH`` entries (development checkouts) are made absolute first."""
    child = dict(environment)
    if child.get("PYTHONPATH"):
        child["PYTHONPATH"] = os.pathsep.join(
            str(Path(entry).resolve()) for entry in child["PYTHONPATH"].split(os.pathsep) if entry)
    return child


def _parameters(value: Any) -> dict[str, Any]:
    """Display parameters of a task failure (e.g. quota usage); dropped when not a small JSON object."""
    if not isinstance(value, dict):
        return {}
    try:
        encoded = json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return {}
    return value if len(encoded) <= 8192 else {}


def _public(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_ref": record["job_ref"],
        "state": record["state"],
        "progress": dict(record["progress"]),
        "failure": None if record["failure"] is None else dict(record["failure"]),
        "result": None if record["result"] is None else dict(record["result"]),
    }


_STAGE = re.compile(r"[a-z][a-z0-9_]{0,31}")
_PARAMETER_KEY = re.compile(r"[a-z][a-z0-9_]{0,31}")


def _progress(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """The progress a task reported, or ``None`` when any part of it is invalid."""
    if value is None:
        return None
    completed, total = value.get("completed_units"), value.get("total_units")
    if type(completed) is not int or type(total) is not int or total < 1 or not 0 <= completed <= total:
        return None
    result: dict[str, Any] = {"completed_units": completed, "total_units": total}
    stage = value.get("stage")
    if stage is not None:
        if not isinstance(stage, str) or not _STAGE.fullmatch(stage):
            return None
        result["stage"] = stage
    parameters = value.get("parameters")
    if parameters is not None:
        # Counts and short labels that fill the translated stage text.
        if (not isinstance(parameters, dict) or len(parameters) > 8 or not all(
                isinstance(key, str) and _PARAMETER_KEY.fullmatch(key)
                and (type(item) is int or (isinstance(item, str) and len(item) <= 64))
                for key, item in parameters.items())):
            return None
        result["parameters"] = dict(parameters)
    for name in ("downloaded_bytes", "total_bytes"):
        item = value.get(name)
        if item is not None:
            if type(item) is not int or item < 0:
                return None
            result[name] = item
    return result


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink():
            return None
        value = json.loads(path.read_text(encoding="utf-8"),
                           parse_constant=lambda item: (_ for _ in ()).throw(ValueError(item)))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, value: dict[str, Any]) -> None:
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            temporary.chmod(0o600)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _key_digest(value: str) -> str:
    if not isinstance(value, str) or not 16 <= len(value) <= 128 or not value.isascii():
        raise RuntimeJobError("idempotency_key_invalid")
    return f"sha256:{hashlib.sha256(value.encode('ascii')).hexdigest()}"


def _require_owner_scope(record: dict[str, Any], owner_scope: str | None) -> None:
    expected = record.get("owner_scope")
    if expected is not None and expected != owner_scope:
        raise RuntimeJobError("job_not_found")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _age(value: str) -> float:
    return (datetime.now(timezone.utc) - _parse_time(value)).total_seconds()
