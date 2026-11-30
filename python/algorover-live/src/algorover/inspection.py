"""Strategy and adapter descriptors produced by the inspection subprocess (decision D16).

Product services must not import installed strategies or NautilusTrader. What only code
can answer -- a strategy's configuration schema, the adapters' credential fields -- is
computed by ``python -m algorover.inspect`` and cached:

* strategy: ``<strategies>/<name>/.descriptor/<first 16 hex of the package digest>.json``
* adapters: ``<state root>/inspect/adapters-<runtime>.json``

A cache miss starts the subprocess in the background (one per cache file, at most
``CONCURRENCY`` at a time) and waits ``WAIT_SECONDS``; a slower inspection answers
``strategy_descriptor_pending`` (retry-safe) and the next request finds the file.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from threading import BoundedSemaphore, Event, Lock, Thread
from typing import Any

from algorover_core.failures import current_request_id
from algorover_core.runtime_jobs import child_environment
from algorover_core.runtime_operations import OwnerFailure

from algorover.platform.network_proxy import company_proxy_url
from algorover.platform.paths import child_process_environment
from algorover.packages.installed import PackageError, package_identity


STRATEGY_SCHEMA = "algorover-strategy-descriptor-v1"
ADAPTER_SCHEMA = "algorover-adapter-descriptor-v1"
CREDENTIAL_CHECK_SCHEMA = "algorover-credential-check-v1"
PACKAGE_CHECK_SCHEMA = "algorover-custom-package-check-v1"
# Saving a custom strategy revision imports it once in a fresh process.
PACKAGE_CHECK_TIMEOUT_SECONDS = 90.0
# A credential check makes two REST reads (each up to three attempts of 6 s through a proxy that
# may drop one, venues/account_readers.py READ_DEADLINE_SECONDS) and one stream login (10 s) after
# importing the adapter; past this the exchange is taken as unreachable.
CREDENTIAL_CHECK_TIMEOUT_SECONDS = 75.0
# One public REST request through the account proxy (20 s inside) after importing the adapter.
VENUE_LISTING_TIMEOUT_SECONDS = 45.0
# The first inspection after an install or an update imports the strategy and NautilusTrader
# in a fresh process (several seconds, more on a cold disk): wait for it rather than answering
# "pending" and making the user click again.
WAIT_SECONDS = 15.0
TIMEOUT_SECONDS = 60.0
CONCURRENCY = 2
LOGGER = logging.getLogger("algorover.services.inspection")
_FRAME = re.compile(r'^  File "([^"]+)", line (\d+), in (\S+)\s*$')
_EXCEPTION_TYPE = re.compile(r"^([A-Za-z_][\w.]*(?:Error|Exception))\b")
_PROJECT_PACKAGES = {"algorover", "algorover_core", "algorover_runtime_host"}
_BASENAME = re.compile(r"^[A-Za-z0-9_]+\.py$")
_FUNCTION = re.compile(r"^(?:<module>|<lambda>|[A-Za-z_][A-Za-z0-9_]{0,80})$")
_REQUEST_ID = re.compile(r"^req_[A-Za-z0-9_-]{8,64}$")
_RESULT_CODE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_STEP = re.compile(r"^[a-z_]{1,32}$")
_VENUE_CODE = re.compile(r"^(?:HTTP \d{3}|-?\d{1,8})$")
_MAX_DETAIL = 1000


def _credential_extra(event: str, result: str, params: dict[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {"event": event, "result": result, "params": params}
    request_id = current_request_id()
    if isinstance(request_id, str) and _REQUEST_ID.fullmatch(request_id):
        extra["request_id"] = request_id
    return extra


def _project_frame(path: str) -> bool:
    parts = path.replace("\\", "/").split("/")
    if "site-packages" in parts:
        index = parts.index("site-packages")
        return index + 1 < len(parts) and parts[index + 1] in _PROJECT_PACKAGES
    return any(part in _PROJECT_PACKAGES for part in parts)


def _location(path: str, line: str, function: str) -> str | None:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    if not _BASENAME.fullmatch(name) or not line.isdigit() or not _FUNCTION.fullmatch(function):
        return None
    number = int(line)
    if not 1 <= number <= 1_000_000:
        return None
    location = f"{name}:{number}:{function}"
    return location if len(location) <= 120 else None


def _clip(text: str) -> str:
    text = text.strip()
    if len(text) <= _MAX_DETAIL:
        return text
    return text[:_MAX_DETAIL] + "…"


def _parse_traceback(stderr: bytes) -> tuple[str, str | None, str] | None:
    """Exception type, innermost project frame, and the exception message."""
    lines = stderr.decode("utf-8", "replace").splitlines()
    error_at: tuple[int, str] | None = None
    frames: list[tuple[str, str, str]] = []
    for index, line in enumerate(lines):
        frame = _FRAME.match(line)
        if frame:
            frames.append((frame.group(1), frame.group(2), frame.group(3)))
            continue
        matched = _EXCEPTION_TYPE.match(line)
        if matched and len(matched.group(1)) <= 80:
            error_at = (index, matched.group(1))
    if error_at is None:
        return None
    index, error_type = error_at
    prefix = error_type + ":"
    message = lines[index][len(prefix):].lstrip() if lines[index].startswith(prefix) else ""
    rest: list[str] = []
    for line in lines[index + 1:]:
        if line.startswith("Traceback ") or _FRAME.match(line):
            break
        rest.append(line)
    if rest:
        message = (message + "\n" + "\n".join(rest)).strip()
    chosen = next((frame for frame in reversed(frames) if _project_frame(frame[0])), None)
    if chosen is None and frames:
        chosen = frames[-1]
    return error_type, (_location(*chosen) if chosen else None), _clip(message)


def _credential_failure_params(venue: str, mode: str, returncode: int, stderr: bytes) -> dict[str, Any]:
    params: dict[str, Any] = {"venue": venue, "mode": mode, "returncode": returncode}
    parsed = _parse_traceback(stderr)
    if parsed is None:
        if stderr:
            params["error"] = "unparsed"
            params["stderr_bytes"] = len(stderr)
            params["detail"] = _clip(stderr.decode("utf-8", "replace"))
        return params
    error_type, location, message = parsed
    params["error"] = error_type
    if location:
        params["at"] = location
    if message:
        params["detail"] = message
    return params


def _classified_params(venue: str, mode: str, value: dict[str, Any]) -> dict[str, Any] | None:
    result = value.get("result")
    if not isinstance(result, str) or result == "ok" or not _RESULT_CODE.fullmatch(result):
        return None
    params: dict[str, Any] = {"venue": venue, "mode": mode}
    failed = next((step for step in value.get("steps") or []
                   if isinstance(step, dict) and step.get("status") == "failed"), None)
    if isinstance(failed, dict):
        step = failed.get("step")
        if isinstance(step, str) and _STEP.fullmatch(step):
            params["step"] = step
        venue_code = failed.get("venue_code")
        if isinstance(venue_code, str) and _VENUE_CODE.fullmatch(venue_code):
            params["venue_code"] = venue_code
    return params


class Inspection:
    def __init__(self, root: Path, runtime_id: str, *, wait_seconds: float = WAIT_SECONDS,
                 timeout_seconds: float = TIMEOUT_SECONDS) -> None:
        self.root = root
        self.runtime_id = runtime_id
        self.wait_seconds = wait_seconds
        self.timeout_seconds = timeout_seconds
        self._runtime_tag = runtime_id.removeprefix("sha256:")[:16]
        self._lock = Lock()
        self._running: dict[Path, Event] = {}
        self._slots = BoundedSemaphore(CONCURRENCY)

    # -- strategies -------------------------------------------------------------------

    def strategy(self, strategies: Path, name: str, *, wait: float | None = None) -> dict[str, Any]:
        """The descriptor of the installed strategy ``name`` under ``strategies``."""
        directory = strategies / name
        if not directory.is_dir():
            raise OwnerFailure("strategy_not_installed")
        try:
            digest = package_identity(directory)
        except PackageError as error:
            raise OwnerFailure(error.code) from error
        # The Win32 path limit is 259 characters. The account key and strategy name
        # already consume most of it, so the cache file keeps only a digest prefix.
        # The full digest and runtime id stay in the file and are checked on read.
        path = directory / ".descriptor" / f"{digest.removeprefix('sha256:')[:16]}.json"
        expected = {"schema": STRATEGY_SCHEMA, "runtime_id": self.runtime_id, "package_digest": digest}
        command = ["describe-strategy", "--strategy", name, "--package-digest", digest]
        value = self._obtain(path, expected, command, self.wait_seconds if wait is None else wait)
        if "error" in value:
            raise OwnerFailure(str(value["error"].get("code") or "strategy_load_failed"))
        return value

    # -- adapters ---------------------------------------------------------------------

    def adapters(self, *, wait: float | None = None) -> list[dict[str, Any]]:
        """Execution adapters with credentials: ``[{venue, modes: {demo: [...], live: [...]}}]``."""
        path = self.root / "inspect" / f"adapters-{self._runtime_tag}.json"
        expected = {"schema": ADAPTER_SCHEMA, "runtime_id": self.runtime_id}
        value = self._obtain(path, expected, ["describe-adapters"], self.wait_seconds if wait is None else wait)
        return list(value.get("adapters", []))

    def prewarm_adapters(self) -> None:
        """Start the adapter inspection now so the first credentials request finds it cached."""
        path = self.root / "inspect" / f"adapters-{self._runtime_tag}.json"
        if self._cached(path, {"schema": ADAPTER_SCHEMA, "runtime_id": self.runtime_id}) is None:
            self._start(path, ["describe-adapters"])

    # -- credential checks ----------------------------------------------------------

    def check_credentials(self, venue: str, mode: str, values: dict[str, str]) -> dict[str, Any]:
        """Run ``check-credentials`` and wait for it; ``values`` reach the child on stdin only."""
        directory = self.root / "inspect" / "credential-checks"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / f"{secrets.token_hex(8)}.json"
        environment = child_environment(child_process_environment(dict(os.environ)))
        environment["ALGOROVER_HOME"] = str(self.root)
        arguments = [sys.executable, "-B", "-m", "algorover.inspect", "check-credentials", "--venue", venue,
                     "--mode", mode, "--runtime-id", self.runtime_id, "--output", str(path)]
        try:
            with self._slots:
                completed = subprocess.run(arguments, env=environment, cwd=self.root, capture_output=True,
                                           input=json.dumps({"values": values}).encode(),
                                           timeout=CREDENTIAL_CHECK_TIMEOUT_SECONDS, check=False)
        except subprocess.TimeoutExpired as error:
            path.unlink(missing_ok=True)
            LOGGER.warning("credential check timed out", extra=_credential_extra(
                "credentials.check_failed", "failed",
                {"venue": venue, "mode": mode, "error": "TimeoutExpired", "detail": _clip(str(error))}))
            return {"venue": venue, "mode": mode, "result": "network_unreachable", "balances": [],
                    "via_company_proxy": bool(company_proxy_url()),
                    "steps": [{"step": "rest", "status": "failed", "code": "network_unreachable",
                               "venue_code": None, "detail": f"no answer within {CREDENTIAL_CHECK_TIMEOUT_SECONDS:g} s"}]}
        except OSError as error:
            LOGGER.warning("credential check could not start", extra=_credential_extra(
                "credentials.check_failed", "failed", {
                    "venue": venue, "mode": mode, "error": type(error).__name__,
                    "detail": _clip(str(error)),
                }))
            raise OwnerFailure("owner_internal_failure") from error
        value = self._cached(path, {"schema": CREDENTIAL_CHECK_SCHEMA, "runtime_id": self.runtime_id})
        path.unlink(missing_ok=True)
        if value is None:
            LOGGER.warning("credential check failed", extra=_credential_extra(
                "credentials.check_failed", "failed",
                _credential_failure_params(venue, mode, completed.returncode, completed.stderr)))
            raise OwnerFailure("owner_internal_failure")
        classified = _classified_params(venue, mode, value)
        if classified is not None:
            LOGGER.warning("credential check rejected", extra=_credential_extra(
                "credentials.check_result", str(value.get("result")), classified))
        elif value.get("result") == "ok":
            # A pass is logged too, so a timeline of checks (the venue's permission changes take
            # minutes to show) can be read from the log, not only its failures.
            checked_at = value.get("checked_at")
            LOGGER.info("credential check passed", extra=_credential_extra("credentials.check_result", "ok", {
                "venue": venue, "mode": mode, **({"checked_at": checked_at} if isinstance(checked_at, str) else {})}))
        return {key: item for key, item in value.items() if key not in {"schema", "runtime_id"}}

    # -- venue listings ---------------------------------------------------------------

    def venue_listings(self, pairs: Any, *, refresh: Any = (), wait: float = 6.0) -> dict[tuple[str, str], dict[str, Any]]:
        """The market lists of ``(venue, mode)`` pairs for the venue selector (PRD 4.7).

        A fresh cached list is used as it is. A missing or expired one (or one named in ``refresh``) is fetched
        in the background, one subprocess per pair; this waits ``wait`` seconds in total and answers ``pending``
        for the pairs still running, whose result the next call finds on disk. Each answer is
        ``{status: fresh | pending | failed, fetched_at, instrument_ids, error_code}``.
        """
        import time
        from datetime import datetime, timezone

        from algorover.venues import listing_cache as cache

        now = datetime.now(timezone.utc)
        started = now.replace(microsecond=0)  # the files carry whole seconds
        refresh = set(refresh)
        running: dict[tuple[str, str], Event] = {}
        for pair in pairs:
            path = cache.listing_path(self.root, *pair)
            listing = cache.read_listing(path, *pair)
            if listing is None or not listing.fresh(now) or pair in refresh:
                running[pair] = self._start(path, ["venue-listing", "--venue", pair[0], "--mode", pair[1]])
        deadline = time.monotonic() + wait
        for event in running.values():
            event.wait(max(0.0, deadline - time.monotonic()))
        states: dict[tuple[str, str], dict[str, Any]] = {}
        for pair in pairs:
            path = cache.listing_path(self.root, *pair)
            listing, failure, event = cache.read_listing(path, *pair), cache.read_failure(path, *pair), running.get(pair)
            if event is not None and not event.is_set():
                states[pair] = {"status": "pending", "fetched_at": None, "instrument_ids": None, "error_code": None}
            elif event is not None and failure is not None and failure.failed_at >= started:
                states[pair] = {"status": "failed", "fetched_at": None, "instrument_ids": None, "error_code": failure.code}
            elif listing is not None and (event is None or listing.fetched_at >= started):
                states[pair] = {"status": "fresh", "fetched_at": listing.fetched_at,
                                "instrument_ids": listing.instrument_ids, "error_code": None}
            else:
                states[pair] = {"status": "failed", "fetched_at": None, "instrument_ids": None, "error_code": "unknown_error"}
        return states

    def refresh_listing(self, venue: str, mode: str, path: Path) -> None:
        """Run ``venue-listing`` and wait for it; its answer is the listing file at ``path`` or the failure
        file beside it. A child that never answers leaves a failure record, so the caller can name a reason.

        The child's exit status is not its answer: one that wrote its files and then died on the way out
        (the native client aborting during interpreter shutdown) has answered, and that answer stands.
        """
        from datetime import datetime, timezone

        from algorover.venues import listing_cache as cache

        started = datetime.now(timezone.utc).replace(microsecond=0)  # the files carry whole seconds
        environment = child_environment(child_process_environment(dict(os.environ)))
        environment["ALGOROVER_HOME"] = str(self.root)
        arguments = [sys.executable, "-B", "-m", "algorover.inspect", "venue-listing", "--venue", venue,
                     "--mode", mode, "--runtime-id", self.runtime_id, "--output", str(path)]
        failure: tuple[str, str] | None = None
        try:
            with self._slots:
                completed = subprocess.run(arguments, env=environment, cwd=self.root, capture_output=True,
                                           timeout=VENUE_LISTING_TIMEOUT_SECONDS, check=False)
            if completed.returncode != 0:
                LOGGER.warning("venue listing failed", extra={
                    "event": "venue_listing.failed", "result": "failed",
                    "params": {"venue": venue, "mode": mode, "returncode": completed.returncode,
                               "stderr": completed.stderr.decode("utf-8", "replace")[-2000:]}})
                if not _answered_since(path, venue, mode, started):
                    failure = ("unknown_error", f"the listing process exited with {completed.returncode}")
        except subprocess.TimeoutExpired:
            failure = ("network_unreachable", f"no answer within {VENUE_LISTING_TIMEOUT_SECONDS:g} s")
        except OSError as error:
            failure = ("unknown_error", type(error).__name__)
        if failure is not None:
            cache.write_json_atomic(cache.error_path(path), cache.failure_record(
                venue, mode, failure[0], failure[1], datetime.now(timezone.utc)))

    # -- custom strategy packages ----------------------------------------------------

    def check_package(self, path: Path, name: str, package_digest: str, presets: list[str]) -> dict[str, Any]:
        """Load the package in ``path`` as ``strategies.<name>`` in a subprocess, check ``presets``
        and answer ``{"problems": [...], "descriptor": {...} | None}`` (``check-package``)."""
        output = path.parent / f".{path.name}.check.json"
        environment = child_environment(child_process_environment(dict(os.environ)))
        environment["ALGOROVER_HOME"] = str(self.root)
        arguments = [sys.executable, "-B", "-m", "algorover.inspect", "check-package", "--path", str(path),
                     "--name", name, "--package-digest", package_digest, "--runtime-id", self.runtime_id,
                     "--output", str(output), *[f"--preset={preset}" for preset in presets]]
        try:
            with self._slots:
                completed = subprocess.run(arguments, env=environment, cwd=self.root, capture_output=True,
                                           timeout=PACKAGE_CHECK_TIMEOUT_SECONDS, check=False)
            value = self._cached(output, {"schema": PACKAGE_CHECK_SCHEMA, "runtime_id": self.runtime_id,
                                          "package_digest": package_digest})
        except subprocess.TimeoutExpired:
            return {"problems": [{"kind": "load_timeout", "message":
                                  f"loading the package took longer than {PACKAGE_CHECK_TIMEOUT_SECONDS:g} s"}],
                    "descriptor": None}
        except OSError as error:
            LOGGER.warning("package check could not start", extra={
                "event": "custom_strategy.check_failed", "result": "failed", "params": {"error": type(error).__name__}})
            raise OwnerFailure("owner_internal_failure") from error
        finally:
            output.unlink(missing_ok=True)
        if value is None:
            LOGGER.warning("package check failed", extra={
                "event": "custom_strategy.check_failed", "result": "failed",
                "params": {"returncode": completed.returncode, "stderr": completed.stderr.decode("utf-8", "replace")[-2000:]}})
            return {"problems": [{"kind": "load_error", "message": "the package check stopped unexpectedly",
                                  "detail": completed.stderr.decode("utf-8", "replace")[-500:]}], "descriptor": None}
        return {"problems": list(value.get("problems") or []), "descriptor": value.get("descriptor")}

    # -- mechanics --------------------------------------------------------------------

    def _obtain(self, path: Path, expected: dict[str, Any], command: list[str], wait: float) -> dict[str, Any]:
        cached = self._cached(path, expected)
        if cached is not None:
            return cached
        finished = self._start(path, command)
        if not finished.wait(wait):
            raise OwnerFailure("strategy_descriptor_pending", retry_safe=True)
        cached = self._cached(path, expected)
        if cached is None:
            raise OwnerFailure("strategy_inspection_failed", retry_safe=True)
        return cached

    @staticmethod
    def _cached(path: Path, expected: dict[str, Any]) -> dict[str, Any] | None:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(value, dict) or any(value.get(key) != item for key, item in expected.items()):
            return None
        return value

    def _start(self, path: Path, command: list[str]) -> Event:
        with self._lock:
            running = self._running.get(path)
            if running is not None:
                return running
            finished = Event()
            self._running[path] = finished
        environment = child_environment(child_process_environment(dict(os.environ)))
        environment["ALGOROVER_HOME"] = str(self.root)
        arguments = [sys.executable, "-B", "-m", "algorover.inspect", *command,
                     "--runtime-id", self.runtime_id, "--output", str(path)]
        Thread(target=self._run, args=(path, arguments, environment, finished),
               name="algorover-inspect", daemon=True).start()
        return finished

    def _run(self, path: Path, arguments: list[str], environment: dict[str, str], finished: Event) -> None:
        try:
            with self._slots:
                completed = subprocess.run(arguments, env=environment, cwd=self.root, capture_output=True,
                                           timeout=self.timeout_seconds, check=False)
            if completed.returncode != 0:
                LOGGER.warning("strategy inspection failed", extra={
                    "event": "inspect.failed", "result": "failed",
                    "params": {"command": arguments[4], "returncode": completed.returncode,
                               "stderr": completed.stderr.decode("utf-8", "replace")[-2000:]}})
        except subprocess.TimeoutExpired:
            LOGGER.warning("strategy inspection timed out", extra={
                "event": "inspect.timeout", "result": "failed", "params": {"command": arguments[4]}})
        except OSError as error:
            LOGGER.warning("strategy inspection could not start", extra={
                "event": "inspect.failed", "result": "failed", "params": {"error": type(error).__name__}})
        finally:
            with self._lock:
                self._running.pop(path, None)
            finished.set()


def _answered_since(path: Path, venue: str, mode: str, started: Any) -> bool:
    """Whether a ``venue-listing`` child wrote its listing or its failure record at or after ``started``."""
    from algorover.venues import listing_cache as cache

    listing, failure = cache.read_listing(path, venue, mode), cache.read_failure(path, venue, mode)
    return ((listing is not None and listing.fetched_at >= started)
            or (failure is not None and failure.failed_at >= started))

