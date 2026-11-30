"""Read-only failure diagnostics over persisted Live evidence.

The owner correlates what AlgoRover already records -- product jobs and the end of their
own output log, trading engine and instance failures and the engines' node log and process
output (all asked from the trading service: ``state.snapshot`` and ``logs.tail``; no trading
files are read here), and the structured application log -- into one bounded, redacted
bundle. It never changes state, retries, cancels orders or repairs.

Evidence stays account-scoped: jobs and runs of other local accounts are not
returned. Application-log lines are machine-wide, so only lines correlated by
identifier or by the subject's time window are included, always redacted; for a
product job the time-window lines are context only and never match a rule (EP-398).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Iterator

from algorover.services.diagnostic_rules import COMPILED_PATTERNS, EFFECT_GUIDANCE, RULES


DIAGNOSTICS_SCHEMA = "algorover-failure-diagnostics-v1"
_FAILED_JOB_STATES = {"failed", "unknown"}
_REFERENCE = re.compile(r"^(?:job|req|diag)_[A-Za-z0-9_-]{8,128}$|^[A-Za-z0-9][A-Za-z0-9_.:-]{2,127}$")
_APP_LOG = re.compile(r"^algorover-(\d{4}-\d{2}-\d{2})-p\d+\.log$")
_NAUTILUS_PROBLEM = re.compile(r"\[(?:ERROR|ERR|WARN|WARNING|CRITICAL)\]|\b(?:ERROR|CRITICAL)\b|OrderRejected|OrderDenied|Traceback|Exception", re.IGNORECASE)
_OUTPUT_PROBLEM = re.compile(r"error|exception|traceback|failed|failure|rejected|denied|refused|timed? ?out|killed|warn", re.IGNORECASE)
_HOME = str(Path.home())
_USER_HOME = re.compile(r"(?:/Users/|/home/|[A-Za-z]:\\Users\\)[^/\\\s\"']+")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_LONG_TOKEN = re.compile(r"(?<![A-Za-z0-9_:/.-])[A-Za-z0-9+/_=-]{40,}")
_BEARER = re.compile(r"(bearer\s+)[^\s\"',;]+", re.IGNORECASE)
_URL_SECRET = re.compile(r"([?&](?:sign|signature|token|key|apikey|api_key|passphrase|secret)=)[^&\s\"']+", re.IGNORECASE)
_URL_USERINFO = re.compile(r"(\b[A-Za-z][A-Za-z0-9+.-]*://)[^/\s@\"']+@")
_JOB_REF = re.compile(r"^job_[A-Za-z0-9_-]{8,128}$")
_MAX_LINE = 400
_MAX_LOG_EVENTS = 40
_MAX_OUTPUT_LINES = 40
# A job's output ends with the traceback of its failure; read only the end of a large log.
_JOB_OUTPUT_BYTES = 256 * 1024
_JOB_OUTPUT_TAIL = 30
_MAX_NAUTILUS_LINES = 40
_MAX_EVIDENCE_PER_RULE = 3
_MAX_MATCHES = 5
_LOG_FILE_BYTES = 16 * 1024 * 1024
_WINDOW_PADDING = timedelta(minutes=2)
_PREPARE_REFUSAL = re.compile(
    r"trading\.instance\.prepare_failed code=([a-z0-9_]+) request_id=([A-Za-z0-9_.:-]+)"
    r"(?: strategy=([A-Za-z0-9][A-Za-z0-9_.+-]*?)(?:@[A-Za-z0-9_.+-]+)?(?=\s|$))?"
)
_PUBLIC_PARAMETERS = ("venue", "mode")


class DiagnosticsReferenceError(ValueError):
    """The reference does not identify a failure visible to this account."""


class FailureDiagnostics:
    def __init__(
        self,
        root: Path,
        account_ref: str | None,
        *,
        log_directory: Path | None = None,
        now: datetime | None = None,
        trading_snapshots: Callable[[str | None], list[tuple[dict[str, Any], dict[str, Any] | None]]] | None = None,
        trading_logs: Callable[[str, bool], dict[str, Any]] | None = None,
    ) -> None:
        self.root = root
        self.account_ref = account_ref
        self.account_root = root / "accounts" / account_ref if account_ref else root
        configured = os.environ.get("ALGOROVER_LOG_DIR")
        self.log_directory = log_directory or (Path(configured).expanduser() if configured else root / "logs")
        self.now = now or datetime.now(timezone.utc)
        self._trading_snapshots = trading_snapshots
        self._trading_logs = trading_logs
        self._accounts_read: list[tuple[dict[str, Any], dict[str, Any] | None]] | None = None

    def list_failures(self, *, since_hours: int = 72, limit: int = 20) -> dict[str, Any]:
        since = self.now - timedelta(hours=since_hours)
        subjects = [subject for subject in self._subjects() if subject["occurred_at"] is None or subject["occurred_at"] >= since]
        linked = {value for subject in subjects for value in _identifiers(subject)}
        log_only = [
            _log_subject(event)
            for event in self._log_events(since, self.now)
            if event["level"] in {"ERROR", "CRITICAL"} and not (_event_identifiers(event) & linked)
        ]
        rows = sorted(subjects + log_only, key=lambda row: row["occurred_at"] or since, reverse=True)
        return {
            "schema": DIAGNOSTICS_SCHEMA,
            "since": _iso(since),
            "failures": [_summary(row) for row in rows[:limit]],
            "truncated": len(rows) > limit,
        }

    def explain(self, reference: str) -> dict[str, Any]:
        if not _REFERENCE.fullmatch(reference):
            raise DiagnosticsReferenceError("reference is invalid")
        subject = self._resolve(reference)
        identifiers = _identifiers(subject) | {reference}
        occurred = subject["occurred_at"] or self.now
        started = subject.get("started_at") or occurred
        window = (min(started, occurred) - _WINDOW_PADDING, max(started, occurred) + _WINDOW_PADDING)
        correlated: list[dict[str, Any]] = []
        nearby: list[dict[str, Any]] = []
        for event in self._log_events(window[0] - timedelta(days=1), window[1] + timedelta(days=1)):
            if _event_identifiers(event) & identifiers or any(value in event["text"] for value in identifiers):
                correlated.append(event)
            elif window[0] <= event["at"] <= window[1] and event["level"] in {"WARNING", "ERROR", "CRITICAL"}:
                nearby.append(event)
        log_events = [
            {**_public_event(event), "correlation": "identifier"} for event in correlated[-_MAX_LOG_EVENTS:]
        ] + [
            {**_public_event(event), "correlation": "time_window"} for event in nearby[-max(0, _MAX_LOG_EVENTS - len(correlated)):]
        ]
        job_lines = self._job_output(subject)
        engine_logs = self._engine_logs(subject) or {}
        output = (engine_logs.get("process_output") or {}).get("lines") or []
        output_lines = _problem_lines("\n".join(map(str, output)), _OUTPUT_PROBLEM, _MAX_OUTPUT_LINES, keep_tail=10)
        # Node lines as Nautilus writes them ("<ts> [LEVEL] <text>"), for the problem filter.
        node_text = "\n".join(f"{entry.get('ts')} [{entry.get('level')}] {entry.get('text')}"
                               for entry in engine_logs.get("lines") or [] if entry.get("source") == "node")
        nautilus_lines = _problem_lines(node_text, _NAUTILUS_PROBLEM, _MAX_NAUTILUS_LINES, keep_tail=0)
        # A product job is matched on its own evidence only. Its time-window lines are whatever else ran on the
        # machine then (other jobs, other venues); matching them named another venue's errors as a backtest's
        # cause (EP-398). Trading failures keep matching their time window. A job's output is shown but not
        # matched either: every failed job has an owner code, and a raw traceback would add generic pattern
        # matches ("Traceback" is the strategy-error pattern) that point the wrong way.
        matched_events = log_events if subject["source"] != "product_job" else [
            event for event in log_events if event["correlation"] == "identifier"]
        corpus = [
            *(line for line in subject["messages"]),
            *(event["message"] for event in matched_events),
            *(event.get("error") or "" for event in matched_events),
            *output_lines,
            *nautilus_lines,
        ]
        matches = _match_rules(subject["failure"].get("code"), corpus)
        effect = subject["failure"].get("effect") or ("unknown" if subject["state"] == "unknown" else None)
        return {
            "schema": DIAGNOSTICS_SCHEMA,
            "subject": _summary(subject),
            "failure": subject["failure"],
            "effect_guidance": EFFECT_GUIDANCE.get(effect or "", "The external effect was not recorded; treat trading effects as unknown until the exchange state is checked."),
            "matches": matches,
            "evidence": {
                "log_events": log_events,
                "job_output": job_lines,
                "process_output": output_lines,
                "nautilus": nautilus_lines,
                "run": subject.get("run"),
            },
            "gaps": _gaps(subject, correlated, bool(engine_logs), job_lines, output_lines, nautilus_lines, matches),
        }

    def _job_output(self, subject: dict[str, Any]) -> list[str]:
        """Problem lines from the end of a failed job's own output: the task prints the cause behind its failure
        code there (EP-398). The job is this account's (``_product_jobs`` filters by owner); lines are scrubbed."""
        job_ref = subject.get("job_ref")
        if subject["source"] != "product_job" or not isinstance(job_ref, str) or not _JOB_REF.fullmatch(job_ref):
            return []
        text = _tail_text(self.root / "runtime-jobs" / job_ref / "output.log", _JOB_OUTPUT_BYTES)
        return _problem_lines(text, _OUTPUT_PROBLEM, _MAX_OUTPUT_LINES, keep_tail=_JOB_OUTPUT_TAIL)

    def _subjects(self) -> list[dict[str, Any]]:
        return [*self._product_jobs(), *self._trading_failures(), *self._prepare_refusals()]

    def _resolve(self, reference: str) -> dict[str, Any]:
        subjects = self._subjects()
        for subject in subjects:
            if reference in _identifiers(subject):
                return subject
        if reference.startswith(("req_", "diag_")):
            events = [event for event in self._log_events(self.now - timedelta(days=30), self.now)
                      if reference in _event_identifiers(event) or reference in event["text"]]
            if events:
                anchor = next((event for event in reversed(events) if event["level"] in {"ERROR", "CRITICAL"}), events[-1])
                return _log_subject(anchor)
        raise DiagnosticsReferenceError("reference was not found for this account")

    def _product_jobs(self) -> Iterator[dict[str, Any]]:
        for record in _json_records(self.root / "runtime-jobs"):
            if record.get("owner_scope") != self.account_ref or record.get("state") not in _FAILED_JOB_STATES:
                continue
            failure = _failure(record.get("failure"))
            yield {
                "source": "product_job",
                "kind": str(record.get("kind") or "job"),
                "job_ref": record.get("job_ref"),
                "run_id": None,
                "strategy": None,
                "state": record.get("state"),
                "request_id": record.get("request_id") or failure.get("request_id"),
                "failure": failure,
                "messages": [],
                "started_at": _time(record.get("created_at")),
                "occurred_at": _time(record.get("updated_at")),
            }

    def _accounts(self) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
        """The user's trading accounts with their snapshots, read once per report. Several accounts run
        at once (ADR 0032): one whose engine does not answer comes without a snapshot and the others stay."""
        if self._accounts_read is None:
            try:
                if self._trading_snapshots is not None:
                    self._accounts_read = list(self._trading_snapshots(self.account_ref))
                else:
                    from algorover.trading_usage import account_trading_snapshots

                    self._accounts_read = account_trading_snapshots(self.account_ref, partial=True)
            except Exception:  # noqa: BLE001 - an unreachable service is not a diagnosable failure here
                self._accounts_read = []
        return self._accounts_read

    def _trading_failures(self) -> Iterator[dict[str, Any]]:
        """Failed engines and instances of this account, as the trading service reports them."""
        for engine, snapshot in self._accounts():
            key = str(engine.get("trading_account_key"))
            # The account the failure is on; a reason's own venue and mode can name another one.
            account = {"venue": str(engine.get("venue") or "").upper() or None, "mode": engine.get("mode")}
            view = (snapshot or {}).get("engine") or engine.get("engine") or {}
            reason = view.get("reason") or {}
            stuck = view.get("state") in {"connecting", "syncing"} and reason.get("code")
            if engine.get("process") in {"crash_loop", "unresponsive"} or view.get("state") == "failed" or stuck:
                yield {
                    "source": "trading_engine", "kind": f"engine.{engine.get('mode')}", "job_ref": key, "run_id": None,
                    "strategy": None, "state": "failed" if not stuck else "retrying", "request_id": None,
                    "failure": {"code": reason.get("code") or f"engine_{engine.get('process')}",
                                "parameters": reason.get("parameters") or {}},
                    "messages": [], "trading_account_key": key, "process_output": True, **account,
                    "started_at": None, "occurred_at": _time(view.get("since")),
                }
            for instance in (snapshot or {}).get("instances", []):
                actual = instance.get("actual") or {}
                if actual.get("state") != "failed":
                    continue
                failure = actual.get("reason") or {}
                yield {
                    "source": "trading_instance", "kind": f"instance.{instance.get('mode')}",
                    "job_ref": instance.get("instance_id"), "run_id": None,
                    "strategy": (instance.get("strategy") or {}).get("slug"), "state": "failed", "request_id": None,
                    "failure": {"code": failure.get("code"), "parameters": failure.get("parameters") or {}},
                    "messages": [], "trading_account_key": key, "process_output": False, **account,
                    "started_at": None, "occurred_at": _time(actual.get("since")),
                }

    def _prepare_refusals(self) -> Iterator[dict[str, Any]]:
        """``instance.prepare`` refusals written to the account engine log.

        Preparing does not fail the engine or create an instance, so the refusal is
        otherwise invisible to this list. The engine records it as an ERROR line.
        """
        keys = [key for engine, _snapshot in self._accounts() if (key := str(engine.get("trading_account_key") or ""))]
        if not keys:
            return

        def tail(key: str) -> list[dict[str, Any]]:
            try:
                return self._logs(key, False).get("lines") or []
            except Exception:  # noqa: BLE001 - one account's log must not hide the others
                return []

        # The accounts' logs are read side by side: the wait is the slowest account's, not the sum.
        with ThreadPoolExecutor(max_workers=min(4, len(keys)), thread_name_prefix="diagnostics-logs") as readers:
            tails = list(readers.map(tail, keys))
        for key, lines in zip(keys, tails):
            for entry in lines:
                if str(entry.get("level", "")).upper() != "ERROR":
                    continue
                match = _PREPARE_REFUSAL.search(str(entry.get("text") or ""))
                if match is None:
                    continue
                code, request_id, strategy = match.group(1), match.group(2), match.group(3)
                occurred = _time(entry.get("ts"))
                stamp = occurred.strftime("%Y%m%dT%H%M%SZ") if occurred is not None else "unknown"
                yield {
                    "source": "log",
                    "kind": "trading.instance.prepare_failed",
                    "job_ref": f"prepare_{code}_{request_id}_{stamp}",
                    "run_id": None,
                    "strategy": strategy,
                    "state": "failed",
                    "request_id": request_id,
                    "failure": {"code": code},
                    "messages": [str(entry.get("text") or "")],
                    "trading_account_key": key,
                    "process_output": False,
                    "started_at": occurred,
                    "occurred_at": occurred,
                }

    def _logs(self, key: str, include_process_output: bool) -> dict[str, Any]:
        provider = self._trading_logs
        if provider is None:
            from algorover.trading_usage import account_trading_logs

            def provider(account: str, include: bool) -> dict[str, Any]:
                return account_trading_logs(account, include_process_output=include)
        result = provider(key, include_process_output)
        return result if isinstance(result, dict) else {}

    def _engine_logs(self, subject: dict[str, Any]) -> dict[str, Any] | None:
        """``logs.tail`` of the subject's trading account (the supervisor answers it from the log
        files while the engine is not running); None for other subjects or when it cannot be asked."""
        key = subject.get("trading_account_key")
        if not key:
            return None
        try:
            return self._logs(key, bool(subject.get("process_output")))
        except Exception:  # noqa: BLE001 - reported as the trading_logs_unavailable gap
            return None

    def _log_events(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        if not self.log_directory.is_dir():
            return []
        events: list[dict[str, Any]] = []
        first, last = (start - timedelta(days=1)).date(), (end + timedelta(days=1)).date()
        try:
            paths = sorted(self.log_directory.iterdir())
        except OSError:
            return []
        for path in paths:
            match = _APP_LOG.match(path.name)
            if not match or not first.isoformat() <= match.group(1) <= last.isoformat():
                continue
            for line in _tail_text(path, _LOG_FILE_BYTES).splitlines():
                event = _parse_log_line(line)
                if event is not None and start <= event["at"] <= end:
                    events.append(event)
        events.sort(key=lambda event: event["at"])
        return events


def _json_records(directory: Path) -> Iterator[dict[str, Any]]:
    if not directory.is_dir():
        return
    for path in sorted(directory.glob("job_*.json")):
        value = _read_json(path)
        if value:
            yield value


def _read_json(path: Path | None, maximum: int = 4 * 1024 * 1024) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > maximum:
            return {}
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _failure(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    allowed = ("code", "category", "phase", "effect", "request_id", "diagnostic_id", "owner", "recovery", "parameters")
    result = {key: value[key] for key in allowed if value.get(key) not in (None, {}, "")}
    if isinstance(value.get("retry"), dict):
        result["retry_safe"] = value["retry"].get("safe")
    elif "retry_safe" in value:
        result["retry_safe"] = value.get("retry_safe")
    if isinstance(value.get("message"), str):
        result["message"] = _scrub(value["message"])
    return json.loads(json.dumps(result, default=str))


def _time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _identifiers(subject: dict[str, Any]) -> set[str]:
    failure = subject.get("failure") or {}
    values = (subject.get("job_ref"), subject.get("run_id"), subject.get("request_id"), failure.get("request_id"), failure.get("diagnostic_id"))
    return {value for value in values if isinstance(value, str) and value}


def _event_identifiers(event: dict[str, Any]) -> set[str]:
    return {value for value in (event.get("request_id"), event.get("job_id"), event.get("run_id"), event.get("diagnostic_id")) if isinstance(value, str) and value}


def _parse_log_line(line: str) -> dict[str, Any] | None:
    try:
        value = json.loads(line)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    at = _time(value.get("timestamp"))
    if at is None:
        return None
    error = value.get("error") if isinstance(value.get("error"), dict) else {}
    error_text = " ".join(str(error.get(key)) for key in ("type", "message") if error.get(key))
    stack = str(error.get("stack") or "")
    if stack:
        # The innermost frame names the failing component.
        frames = [item.strip() for item in stack.splitlines() if item.strip().startswith("File ")]
        if frames:
            error_text = f"{error_text} | {frames[-1]}"
    params = value.get("params")
    return {
        "at": at,
        "level": str(value.get("level") or "INFO").upper(),
        "event": str(value.get("event") or "application.message"),
        "message": _scrub(str(value.get("message") or "")),
        "error": _scrub(error_text) if error_text else None,
        "params": _scrub(json.dumps(params, ensure_ascii=False, default=str)) if params not in (None, {}) else None,
        "request_id": value.get("request_id"),
        "job_id": value.get("job_id"),
        "run_id": value.get("run_id"),
        "diagnostic_id": value.get("diagnostic_id"),
        "text": line[:4000],
    }


def _public_event(event: dict[str, Any]) -> dict[str, Any]:
    result = {
        "at": _iso(event["at"]),
        "level": event["level"],
        "event": event["event"],
        "message": event["message"],
    }
    for key in ("error", "params", "request_id", "job_id", "run_id", "diagnostic_id"):
        if event.get(key):
            result[key] = event[key] if key in {"error", "params"} else str(event[key])[:160]
    return result


def _log_subject(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": "log",
        "kind": event["event"],
        "job_ref": event.get("job_id") if isinstance(event.get("job_id"), str) else None,
        "run_id": event.get("run_id") if isinstance(event.get("run_id"), str) else None,
        "strategy": None,
        "state": "failed",
        "request_id": event.get("request_id") if isinstance(event.get("request_id"), str) else None,
        "failure": {key: value for key, value in (("diagnostic_id", event.get("diagnostic_id")),) if isinstance(value, str)},
        "messages": [event["message"], *( [event["error"]] if event.get("error") else [])],
        "started_at": event["at"],
        "occurred_at": event["at"],
    }


def _summary(subject: dict[str, Any]) -> dict[str, Any]:
    failure = subject.get("failure") or {}
    reference = subject.get("job_ref") or subject.get("run_id") or subject.get("request_id") or failure.get("diagnostic_id")
    headline = failure.get("code") or next((message for message in subject.get("messages") or [] if message), None)
    return {
        "reference": reference,
        "source": subject["source"],
        "kind": subject["kind"],
        "state": subject["state"],
        "occurred_at": _iso(subject.get("occurred_at")),
        "code": failure.get("code"),
        "phase": failure.get("phase"),
        "effect": failure.get("effect"),
        "strategy": subject.get("strategy"),
        "job_ref": subject.get("job_ref"),
        "run_id": subject.get("run_id"),
        "request_id": subject.get("request_id"),
        "diagnostic_id": failure.get("diagnostic_id"),
        "headline": _scrub(str(headline))[:200] if headline else None,
        "venue": subject.get("venue"),
        "mode": subject.get("mode"),
        "parameters": _public_parameters(failure.get("parameters")),
    }


def _public_parameters(parameters: object) -> dict[str, str]:
    """What a row may say about its failure: reasons also carry raw ``detail`` text, and this list reaches the model."""
    if not isinstance(parameters, dict):
        return {}
    return {key: _scrub(value)[:64] for key in _PUBLIC_PARAMETERS if isinstance(value := parameters.get(key), str) and value}


def _tail_text(path: Path, maximum: int) -> str:
    try:
        if path.is_symlink() or not path.is_file():
            return ""
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - maximum))
            return handle.read(maximum).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _problem_lines(text: str, pattern: re.Pattern[str], limit: int, *, keep_tail: int) -> list[str]:
    lines = [line.rstrip() for line in re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text).splitlines() if line.strip()]
    if not lines:
        return []
    # Problem lines anywhere in the tail, plus the last ``keep_tail`` lines
    # because a crash often ends without an explicit error marker.
    tail_start = max(0, len(lines) - keep_tail)
    chosen = sorted({index for index, line in enumerate(lines) if pattern.search(line)} | set(range(tail_start, len(lines))))
    selected: list[str] = []
    for index in chosen[-limit:]:
        cleaned = _scrub(lines[index])
        if not selected or selected[-1] != cleaned:
            selected.append(cleaned)
    return selected


def _match_rules(code: object, corpus: list[str]) -> list[dict[str, Any]]:
    normalized = str(code).lower() if code else ""
    matches: list[dict[str, Any]] = []
    for rule in RULES:
        by_code = bool(normalized) and normalized in {value.lower() for value in rule["codes"]}
        evidence: list[str] = []
        for line in corpus:
            if line and any(pattern.search(line) for pattern in COMPILED_PATTERNS[rule["id"]]) and line not in evidence:
                evidence.append(line[:_MAX_LINE])
        if not by_code and not evidence:
            continue
        matches.append({
            "rule_id": rule["id"],
            "category": rule["category"],
            "title": rule["title"],
            "confidence": "owner_classified" if by_code else "pattern_match",
            "cause": rule["cause"],
            "actions": list(rule["actions"]),
            "verify": rule["verify"],
            "evidence": evidence[-_MAX_EVIDENCE_PER_RULE:],
            "evidence_count": len(evidence),
        })
    matches.sort(key=lambda item: (item["confidence"] != "owner_classified", -item["evidence_count"]))
    return matches[:_MAX_MATCHES]


def _gaps(
    subject: dict[str, Any],
    correlated: list[dict[str, Any]],
    engine_logs_read: bool,
    job_lines: list[str],
    output_lines: list[str],
    nautilus_lines: list[str],
    matches: list[dict[str, Any]],
) -> list[str]:
    gaps: list[str] = []
    if not correlated:
        gaps.append("no_identifier_correlated_log_lines")
    if subject["source"] == "product_job" and not job_lines:
        gaps.append("job_output_missing")
    if subject["failure"].get("diagnostic_id") and not any(subject["failure"]["diagnostic_id"] in event["text"] for event in correlated):
        gaps.append("diagnostic_id_not_written_to_log")
    if subject.get("trading_account_key") and not engine_logs_read:
        gaps.append("trading_logs_unavailable")
    elif engine_logs_read:
        if subject.get("process_output") and not output_lines:
            gaps.append("process_output_missing")
        if not nautilus_lines:
            gaps.append("nautilus_log_missing_or_clean")
    if not subject["failure"].get("code"):
        gaps.append("no_owner_failure_code")
    if not matches:
        gaps.append("unclassified")
    return gaps


def _scrub(text: str) -> str:
    """Remove secrets, personal data and local paths from outbound evidence."""
    from algorover.platform.logging import redact

    # Bearer and URL secrets first: the generic key=value redaction would
    # consume the word "Bearer" and leave the token itself behind.
    value = _BEARER.sub(r"\1[REDACTED]", str(text))
    value = _URL_SECRET.sub(r"\1[REDACTED]", value)
    value = _URL_USERINFO.sub(r"\1[REDACTED]@", value)  # a proxy URL's user and password
    value = str(redact(value))
    if _HOME and len(_HOME) > 1:
        value = value.replace(_HOME, "~")
    value = _USER_HOME.sub("~", value)
    value = _EMAIL.sub("[EMAIL]", value)
    value = _LONG_TOKEN.sub("[TOKEN]", value)
    return value[:_MAX_LINE] + ("…" if len(value) > _MAX_LINE else "")


class DiagnosticsService:
    """``diagnostics.failure.*`` for the signed-in account."""

    def __init__(self, root: Path, account: Callable[[], str | None]) -> None:
        self.root = root
        self._account = account

    def list(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return FailureDiagnostics(self.root, self._account()).list_failures(
            since_hours=int(arguments.get("since_hours", 72)), limit=int(arguments.get("limit", 20)))

    def explain(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover_core.runtime_operations import OwnerFailure

        try:
            return FailureDiagnostics(self.root, self._account()).explain(str(arguments["reference"]))
        except DiagnosticsReferenceError as error:
            raise OwnerFailure("diagnostic_reference_not_found") from error
