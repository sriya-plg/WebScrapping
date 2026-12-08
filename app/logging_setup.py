"""Centralized chronological workflow logging with OWASP redaction and OpenTelemetry fields.

Routine log categories:
  1. [WEBSITE]   - Carrier website navigation and access status
  2. [API]       - Relevant carrier and TMS API calls with timing, status, and failure kind
  3. [PRO ENTRY] - PRO input and submission into carrier portal
  4. [SCRAPE]    - Concise normalized shipment tracking outcomes
  5. [TMS]       - Concise TMS AddCarrierActivity submission outcomes
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

run_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("run_id", default="-")
carrier_var: contextvars.ContextVar[str] = contextvars.ContextVar("carrier", default="-")
client_var: contextvars.ContextVar[str] = contextvars.ContextVar("client", default="-")

CATEGORY_WEBSITE = "WEBSITE"
CATEGORY_API = "API"
CATEGORY_PRO_ENTRY = "PRO ENTRY"
CATEGORY_SCRAPE = "SCRAPE"
CATEGORY_TMS = "TMS"

ROUTINE_CATEGORIES = frozenset(
    {
        CATEGORY_WEBSITE,
        CATEGORY_API,
        CATEGORY_PRO_ENTRY,
        CATEGORY_SCRAPE,
        CATEGORY_TMS,
    }
)

EVENT_LOGGER_NAME = "tracker"
event_logger = logging.getLogger(EVENT_LOGGER_NAME)
event_logger.propagate = True

LIFECYCLE_LOGGER_NAME = "tracker.lifecycle"
lifecycle_logger = logging.getLogger(LIFECYCLE_LOGGER_NAME)
lifecycle_logger.propagate = True

_SECRETS: set[str] = set()
_KEY_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|token|authorization|cookie|set-cookie|csrf[-_a-z]*|api[-_]?key|secret[-_]?key|cf_clearance)"
    r"(\"?\s*[:=]\s*\"?)([^\s\",;&]+)"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9\-._~+/]+=*)")


def register_secret(value: str | None) -> None:
    if value and len(value) >= 4:
        _SECRETS.add(value)


def redact(text: str) -> str:
    for secret in _SECRETS:
        text = text.replace(secret, "***")
    text = _KEY_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)
    return _BEARER_RE.sub(lambda m: f"{m.group(1)}***", text)


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


def _clean_scalar(value: Any, max_len: int = 300) -> str:
    """Sanitize a scalar log field (OWASP CRLF/control-char/ANSI removal + secret redaction)."""
    raw = str(value) if value is not None else ""
    raw = _ANSI_RE.sub("", raw)
    cleaned = re.sub(r"[\r\n\x00-\x1f\x7f]+", " ", raw).strip()
    cleaned = redact(cleaned)
    if len(cleaned) > max_len:
        return f"{cleaned[: max_len - 3]}..."
    return cleaned


def _format_json(value: Any, max_chars: int = 12000) -> str:
    try:
        text = json.dumps(_sanitize_json_value(value), default=str, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        text = redact(str(value))
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n... (+{len(text) - max_chars} chars truncated)"


def _format_value(value: Any) -> str:
    """Render a concise, shell/log-friendly field value."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = _clean_scalar(value)
    if not text or any(ch.isspace() for ch in text) or "=" in text:
        return json.dumps(text, ensure_ascii=False)
    return text


def _kv_pairs(pairs: list[tuple[str, Any]]) -> str:
    return " ".join(f"{k}={_format_value(v)}" for k, v in pairs if v is not None and v != "")


def safe_endpoint(url: str | None) -> str:
    """Strip query/fragment and redact secrets from URLs while preserving API pattern labels."""
    raw = (url or "").strip()
    if not raw:
        return "-"
    cleaned = re.sub(r"^\(\?[a-zA-Z]+\)", "", raw)
    if "://" in cleaned or cleaned.startswith("/"):
        parts = urlsplit(cleaned)
        if parts.scheme and parts.netloc:
            return redact(f"{parts.scheme}://{parts.netloc}{parts.path or '/'}")
        return redact(parts.path or cleaned)
    return redact(cleaned)


def classify_failure(
    exc_or_msg: Exception | str | None = None,
    *,
    http_status: int | None = None,
    step: str | None = None,
) -> str:
    """Classify an error into timeout, response_capture_failure, network_error, challenge, or api_error."""
    type_name = type(exc_or_msg).__name__.lower() if isinstance(exc_or_msg, Exception) else ""
    msg = (str(exc_or_msg) if exc_or_msg is not None else "").lower()
    step_lower = (step or "").lower()

    if "challenge" in type_name or "challenge" in msg or "captcha" in msg or "block marker" in msg:
        return "challenge"
    if (
        "no tracking json response matched" in msg
        or "no ngt shipment detail graphql response captured" in msg
        or "no carrier json" in msg
        or "response was not valid json" in msg
        or ("wait for api response" in step_lower and (http_status is None or http_status < 400))
    ):
        return "response_capture_failure"
    if "network" in type_name or any(
        marker in msg
        for marker in (
            "net::err_",
            "connection",
            "econnrefused",
            "econnreset",
            "name or service not known",
            "dns",
            "network",
        )
    ):
        return "network_error"
    if "timeout" in type_name or "timed out" in msg or "timeout" in msg:
        return "timeout"
    if http_status is not None and http_status >= 400:
        return "api_error"
    if any(k in type_name for k in ("backend", "http", "api")) or "rejected" in msg:
        return "api_error"
    return "api_error"


def _record_fields(r: logging.LogRecord) -> dict:
    fields = dict(getattr(r, "fields", {}) or {})
    for key, value in r.__dict__.items():
        if key in (
            "name",
            "msg",
            "args",
            "created",
            "filename",
            "funcName",
            "levelname",
            "levelno",
            "lineno",
            "module",
            "msecs",
            "message",
            "pathname",
            "process",
            "processName",
            "relativeCreated",
            "thread",
            "threadName",
            "exc_info",
            "exc_text",
            "stack_info",
            "taskName",
            "fields",
            "category",
            "lifecycle",
        ):
            continue
        if key.startswith("_"):
            continue
        fields.setdefault(key, value)
    return fields


def _context_dict() -> dict[str, str]:
    return {
        "run_id": run_id_var.get(),
        "client": client_var.get(),
        "carrier": carrier_var.get(),
    }


_SENSITIVE_KEY_RE = re.compile(
    r"(?i)^(password|passwd|username|user_?name|secret|secret_?key|token|authorization|cookie|set[-_]?cookie|api[-_]?key|credential|cf_clearance)$"
)


def is_debug_enabled() -> bool:
    """Return True when DEBUG / SCRAPER_DEBUG env var or DEBUG log level is enabled."""
    for env_name in ("SCRAPER_DEBUG", "DEBUG"):
        val = os.environ.get(env_name, "").strip().lower()
        if val in ("1", "true", "yes"):
            return True
    return event_logger.isEnabledFor(logging.DEBUG)


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {
            k: ("***" if _SENSITIVE_KEY_RE.match(str(k)) else _sanitize_json_value(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_json_value(v) for v in value]
    return value


class JsonFormatter(logging.Formatter):
    def format(self, r: logging.LogRecord) -> str:
        ctx = _context_dict()
        d: dict[str, Any] = {
            "ts": datetime.fromtimestamp(r.created, tz=timezone.utc).isoformat(),
            "level": r.levelname,
            "trace_id": ctx["run_id"],
            "run_id": ctx["run_id"],
            "client": ctx["client"],
            "carrier": ctx["carrier"],
            "msg": redact(r.getMessage()),
        }
        category = getattr(r, "category", None)
        is_lifecycle = bool(getattr(r, "lifecycle", False))
        if category:
            d["category"] = category
        elif is_lifecycle:
            d["event"] = "lifecycle"
        else:
            d["logger"] = r.name
        for k, v in _record_fields(r).items():
            d[k] = _sanitize_json_value(v)
        if r.exc_info and not category and not is_lifecycle:
            d["exc"] = redact(self.formatException(r.exc_info))
        return json.dumps(d, default=str)


class ConsoleFormatter(logging.Formatter):
    """Clean chronological console & file formatter preserving run/client/carrier isolation."""

    def format(self, r: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(r.created, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        ctx_parts = []
        run_id = run_id_var.get()
        client = client_var.get()
        carrier = carrier_var.get()
        if run_id and run_id != "-":
            ctx_parts.append(f"run={run_id}")
        if client and client != "-":
            ctx_parts.append(f"client={client}")
        if carrier and carrier != "-":
            ctx_parts.append(f"carrier={carrier}")
        ctx = f" [{' '.join(ctx_parts)}]" if ctx_parts else ""
        category = getattr(r, "category", None)
        is_lifecycle = bool(getattr(r, "lifecycle", False))
        msg = redact(r.getMessage())
        if category or is_lifecycle:
            line = f"{ts} {r.levelname:5}{ctx} | {msg}"
        else:
            fields = _record_fields(r)
            if fields:
                detail = " ".join(f"{k}={_format_value(v)}" for k, v in fields.items())
                msg = f"{msg} | {detail}"
            line = f"{ts} {r.levelname:5} {r.name}{ctx} | {msg}"
        if r.exc_info and not category and not is_lifecycle:
            line = f"{line}\n{redact(self.formatException(r.exc_info))}"
        return line


class FlushFileHandler(logging.FileHandler):
    """FileHandler that flushes after every record so crashes never lose trailing logs."""

    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        try:
            self.flush()
        except Exception:
            pass


class StdoutTee:
    """Mirror direct stdout writes to a run log without intercepting logger output."""

    def __init__(self, stream, file_handler: FlushFileHandler):
        self.stream = stream
        self.file_handler = file_handler

    def write(self, value: str) -> int:
        written = self.stream.write(value)
        try:
            self.file_handler.acquire()
            try:
                if self.file_handler.stream is not None:
                    self.file_handler.stream.write(value)
                    self.file_handler.flush()
            finally:
                self.file_handler.release()
        except Exception:
            pass
        return len(value) if written is None else written

    def flush(self) -> None:
        self.stream.flush()
        try:
            self.file_handler.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self.stream, name)


def setup_logging(level: str = "INFO", log_format: str = "console", logs_dir: str | Path = "logs") -> None:
    Path(logs_dir).mkdir(parents=True, exist_ok=True)
    h = logging.StreamHandler(sys.stdout)
    fmt = (log_format or "console").lower().strip()
    h.setFormatter(JsonFormatter() if fmt == "json" else ConsoleFormatter())
    root = logging.getLogger()
    root.handlers[:] = [h]
    root.setLevel(level)
    for noisy in ("httpx", "httpcore", "playwright", "patchright", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        from app.observability.crash_hooks import install_exception_hooks
        install_exception_hooks(root)
    except Exception:
        pass


@contextmanager
def run_file_logger(run_id: str | None = None, logs_dir: str | Path = "logs", level: str | None = None):
    """Context manager attaching a per-run timestamped log file in logs_dir to root logger."""
    p = Path(logs_dir)
    p.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    rid = run_id or run_id_var.get()
    if not rid or rid == "-":
        rid = uuid.uuid4().hex[:12]
        run_id_var.set(rid)

    filename = f"run_{ts}_{rid}.log"
    log_file = p / filename

    handler = FlushFileHandler(str(log_file), encoding="utf-8")
    handler.setFormatter(ConsoleFormatter())
    if level:
        handler.setLevel(level)

    root = logging.getLogger()
    orig_root_level = root.level
    if root.level > logging.INFO:
        root.setLevel(logging.INFO)
    root.addHandler(handler)

    orig_stdout = sys.stdout
    sys.stdout = StdoutTee(orig_stdout, handler)
    try:
        from app.observability.crash_hooks import StderrTee, install_exception_hooks
        install_exception_hooks(root)
        orig_stderr = sys.stderr
        sys.stderr = StderrTee(orig_stderr, lambda msg: root.error("stderr | %s", msg))
        stderr_redirected = True
    except Exception:
        orig_stderr = sys.stderr
        stderr_redirected = False

    try:
        yield log_file
    finally:
        if stderr_redirected:
            try:
                sys.stderr.flush()
                sys.stderr = orig_stderr
            except Exception:
                pass
        sys.stdout = orig_stdout
        try:
            handler.flush()
            root.removeHandler(handler)
            handler.close()
            root.setLevel(orig_root_level)
        except Exception:
            pass


def append_run_output(log_file: str | Path | None, output: str) -> None:
    """Append output emitted immediately after a run's logging context closes."""
    if log_file is None:
        return
    with Path(log_file).open("a", encoding="utf-8") as stream:
        stream.write(output)
        if not output.endswith("\n"):
            stream.write("\n")


def log(logger: logging.Logger, level: int, msg: str, **fields) -> None:
    logger.log(level, msg, extra={"fields": fields})


def log_lifecycle(event: str, *, level: int = logging.INFO, **fields) -> None:
    """Emit a chronological workflow milestone (RUN STARTED, CARRIER COMPLETED, RUN SUMMARY)."""
    detail = _kv_pairs(list(fields.items()))
    msg = f"{event} {detail}".strip() if detail else event
    lifecycle_logger.log(level, msg, extra={"lifecycle": True, "fields": {"event": event, **fields}})


def log_website(
    *,
    carrier: str,
    url: str,
    status: str,
    final_url: str | None = None,
    http_status: int | None = None,
    duration_ms: float | None = None,
    attempt: int | None = None,
    failure_kind: str | None = None,
    reason: str | None = None,
) -> None:
    """Emit the [WEBSITE] access log for carrier portal navigation."""
    clean_url = safe_endpoint(url)
    clean_final = safe_endpoint(final_url) if final_url is not None else None
    fields: dict[str, Any] = {
        "carrier": carrier,
        "url": clean_url,
        "status": status,
    }
    if clean_final is not None:
        fields["final_url"] = clean_final
    if http_status is not None:
        fields["http_status"] = http_status
    if duration_ms is not None:
        fields["duration_ms"] = round(duration_ms, 1)
    if attempt is not None:
        fields["attempt"] = attempt
    if failure_kind:
        fields["failure_kind"] = failure_kind
    if reason:
        fields["reason"] = _clean_scalar(reason)

    level = logging.INFO if status == "SUCCESS" else logging.ERROR
    if status == "SUCCESS":
        kv = _kv_pairs(
            [
                ("carrier", carrier),
                ("access", "SUCCESS"),
                ("url", clean_url),
                ("final_url", clean_final or clean_url),
                ("http_status", http_status or 200),
                ("duration_ms", round(duration_ms, 1) if duration_ms is not None else None),
                ("attempt", attempt),
            ]
        )
    else:
        kv = _kv_pairs(
            [
                ("carrier", carrier),
                ("access", "FAILED"),
                ("url", clean_url),
                ("http_status", http_status),
                ("failure_kind", failure_kind or "network_error"),
                ("duration_ms", round(duration_ms, 1) if duration_ms is not None else None),
                ("attempt", attempt),
                ("reason", _clean_scalar(reason or "unknown error")),
            ]
        )
    event_logger.log(level, f"[WEBSITE] {kv}", extra={"category": CATEGORY_WEBSITE, "fields": fields})


def log_api(
    *,
    method: str,
    endpoint: str,
    carrier: str,
    ref: str,
    status: str,
    http_status: int | None = None,
    duration_ms: float | None = None,
    attempt: int = 1,
    failure_kind: str | None = None,
    detail: str | None = None,
    reason: str | None = None,
    response_body: Any = None,
) -> None:
    """Emit a structured [API] log for a relevant carrier or TMS API call."""
    clean_ep = safe_endpoint(endpoint)
    clean_method = (method or "HTTP").upper()
    clean_ref = _clean_scalar(ref or "-") or "-"
    clean_carrier = carrier or "-"
    fields: dict[str, Any] = {
        "method": clean_method,
        "endpoint": clean_ep,
        "carrier": clean_carrier,
        "ref": clean_ref,
        "http_status": http_status,
        "duration_ms": round(duration_ms, 1) if duration_ms is not None else None,
        "attempt": attempt,
        "status": status,
    }
    if failure_kind:
        fields["failure_kind"] = failure_kind
    if detail:
        fields["detail"] = _clean_scalar(detail)
    if reason:
        fields["reason"] = _clean_scalar(reason)

    level = logging.INFO if status == "SUCCESS" else logging.ERROR
    kv = _kv_pairs(
        [
            ("method", clean_method),
            ("endpoint", clean_ep),
            ("carrier", clean_carrier),
            ("ref", clean_ref),
            ("http_status", http_status if http_status is not None else "-"),
            ("duration_ms", round(duration_ms, 1) if duration_ms is not None else None),
            ("attempt", attempt),
            ("status", status),
            ("failure_kind", failure_kind),
            ("detail", detail),
            ("reason", reason),
        ]
    )
    message = f"[API] {kv}"
    if is_debug_enabled() and response_body not in (None, ""):
        fields["api_response"] = _sanitize_json_value(response_body)
        message = f"{message}\napi_response:\n{_format_json(response_body)}"
    event_logger.log(level, message, extra={"category": CATEGORY_API, "fields": fields})


def log_pro_entry(
    *,
    carrier: str,
    pros: list[str],
    entry_status: str,
    submit_status: str,
    duration_ms: float | None = None,
    reason: str | None = None,
    attempt: int | str | None = None,
    failure_kind: str | None = None,
) -> None:
    """Emit the [PRO ENTRY] log for one PRO batch entry/submission attempt."""
    pros_text = ",".join(pros)
    fields: dict[str, Any] = {
        "carrier": carrier,
        "pros": list(pros),
        "count": len(pros),
        "entry_status": entry_status,
        "submit_status": submit_status,
    }
    if attempt is not None:
        fields["attempt"] = attempt
    if duration_ms is not None:
        fields["duration_ms"] = round(duration_ms, 1)
    if failure_kind:
        fields["failure_kind"] = failure_kind
    if reason:
        fields["reason"] = _clean_scalar(reason)

    if entry_status == "FAILED" or submit_status == "FAILED":
        level = logging.ERROR
    elif entry_status == "NOT_ATTEMPTED" or submit_status == "NOT_ATTEMPTED":
        level = logging.WARNING
    else:
        level = logging.INFO

    kv = _kv_pairs(
        [
            ("carrier", carrier),
            ("pros", pros_text),
            ("count", len(pros)),
            ("entry", entry_status),
            ("submit", submit_status),
            ("attempt", attempt),
            ("duration_ms", round(duration_ms, 1) if duration_ms is not None else None),
            ("failure_kind", failure_kind),
            ("reason", reason),
        ]
    )
    event_logger.log(level, f"[PRO ENTRY] {kv}", extra={"category": CATEGORY_PRO_ENTRY, "fields": fields})


def log_scrape(
    *,
    carrier: str,
    pro: str,
    housebill: str,
    outcome: str,
    content: dict[str, Any] | None = None,
    affected: list[str] | None = None,
    count: int | None = None,
    failure_kind: str | None = None,
    reason: str | None = None,
) -> None:
    """Emit a concise [SCRAPE] log for one PRO or a summarized carrier-level failure."""
    fields: dict[str, Any] = {
        "carrier": carrier,
        "pro": pro,
        "housebill": housebill,
        "outcome": outcome,
    }
    if count is not None:
        fields["count"] = count
    if affected is not None:
        fields["affected"] = list(affected)
    if failure_kind:
        fields["failure_kind"] = failure_kind
    if reason:
        fields["reason"] = _clean_scalar(reason)
    if content:
        fields["tracking"] = {k: v for k, v in content.items() if v not in (None, "", [])}

    if outcome == "ERROR":
        level = logging.ERROR
    elif outcome == "NOT_FOUND":
        level = logging.WARNING
    else:
        level = logging.INFO

    pairs: list[tuple[str, Any]] = [
        ("carrier", carrier),
        ("housebill", housebill or "-"),
        ("pro", pro or "-"),
        ("outcome", outcome),
    ]
    if count is not None:
        pairs.append(("count", count))
    if affected:
        pairs.append(("affected", ",".join(affected)))
    if content:
        for field_key in (
            "tracking_status",
            "raw_status",
            "delivered",
            "origin",
            "destination",
            "pickup_date",
            "delivery_date",
            "eta",
            "pieces",
            "weight",
            "service_level",
            "pod_name",
            "pod_datetime",
            "events_count",
            "latest_event",
        ):
            val = content.get(field_key)
            if val not in (None, "", []):
                pairs.append((field_key, val))
    if failure_kind:
        pairs.append(("failure_kind", failure_kind))
    if reason:
        pairs.append(("reason", reason))

    message = f"[SCRAPE] {_kv_pairs(pairs)}"
    if content:
        message = f"{message}\nscraped_content:\n{_format_json(content)}"
    event_logger.log(level, message, extra={"category": CATEGORY_SCRAPE, "fields": fields})


def log_tms(
    *,
    carrier: str,
    housebill: str,
    pro: str,
    post_status: str,
    payload: dict[str, Any] | None = None,
    http_status: int | None = None,
    duration_ms: float | None = None,
    ml_status: int | None = None,
    tracking_status: str | None = None,
    events_count: int | None = None,
    response_summary: str | None = None,
    affected: list[str] | None = None,
    count: int | None = None,
    failure_kind: str | None = None,
    reason: str | None = None,
) -> None:
    """Emit [TMS] submission outcome with exact payload once (no duplicates)."""
    fields: dict[str, Any] = {
        "carrier": carrier,
        "housebill": housebill,
        "pro": pro,
        "post_status": post_status,
    }
    if http_status is not None:
        fields["http_status"] = http_status
    if duration_ms is not None:
        fields["duration_ms"] = round(duration_ms, 1)
    if ml_status is not None:
        fields["ml_status"] = ml_status
    if tracking_status:
        fields["tracking_status"] = tracking_status
    if events_count is not None:
        fields["events_count"] = events_count
    if count is not None:
        fields["count"] = count
    if affected is not None:
        fields["affected"] = list(affected)
    if failure_kind:
        fields["failure_kind"] = failure_kind
    if response_summary:
        fields["response"] = _clean_scalar(response_summary, max_len=200)
    if reason:
        fields["reason"] = _clean_scalar(reason)
    if payload is not None:
        fields["payload"] = _sanitize_json_value(payload)

    if post_status == "FAILED":
        level = logging.ERROR
    elif post_status == "SKIPPED":
        level = logging.WARNING
    else:
        level = logging.INFO

    kv = _kv_pairs(
        [
            ("carrier", carrier),
            ("housebill", housebill or "-"),
            ("pro", pro or "-"),
            ("post", post_status),
            ("count", count),
            ("affected", ",".join(affected) if affected else None),
            ("http_status", http_status),
            ("duration_ms", round(duration_ms, 1) if duration_ms is not None else None),
            ("ml_status", ml_status),
            ("tracking_status", tracking_status),
            ("events_count", events_count),
            ("failure_kind", failure_kind),
            ("response", response_summary),
            ("reason", reason),
        ]
    )
    message = f"[TMS] {kv}"
    if payload is not None:
        message = f"{message}\ntms_payload:\n{_format_json(payload)}"
    event_logger.log(level, message, extra={"category": CATEGORY_TMS, "fields": fields})
