"""BaseCarrier contract and typed carrier definition models.

Every carrier lives under ``app/carriers/<carrier>/`` and owns its own typed config,
browser scraping workflow, raw JSON parsing, and TMS payload customization.
"""
from __future__ import annotations

import asyncio
import logging
import time
import traceback
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, ClassVar, Iterator

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.browser.base import BrowserConfig, BrowserProvider, BrowserSession, CapturedResponse
from app.browser.session_utils import session_key
from app.carriers.shared.browser_actions import (
    dismiss_consent,
    human_delay,
    return_to_url,
    safe_error,
    safe_url,
    save_diagnostic,
)
from app.carriers.shared.login import LoginConfig, ensure_logged_in
from app.carriers.shared.parsing import clean_pro
from app.exceptions import ChallengeError
from app.logging_setup import (
    carrier_var,
    classify_failure,
    client_var,
    log_api,
    log_pro_entry,
    log_website,
    run_id_var,
    safe_endpoint,
)
from app.observability.artifacts import check_block_page, save_failure_artifacts
from app.observability.tracing import traced_step
from app.models import (
    CaptureOutcome,
    CarrierConfig,
    ScrapeBatchResult,
    TrackingJob,
    TrackingResult,
)
from app.tms.payload import ActivityContext, CarrierActivityPayload, build_activity_payload

logger = logging.getLogger(__name__)


class CarrierLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_concurrency: int = 1
    min_delay_s: float = 4.0
    max_delay_s: float = 11.0
    retries: int = 3
    backoff_base_s: float = 2.0
    backoff_cap_s: float = 60.0
    breaker_threshold: int = 3
    breaker_cooldown_s: int = 1800


class CarrierDefinition(BaseModel):
    """Typed declarative configuration owned by a single carrier package.

    Runtime values (trackingUrl, billTo, active state, processingFrequency, processingDelay)
    are supplied by the backend API and are never stored here.
    """

    model_config = ConfigDict(extra="forbid")

    code: str
    name: str
    aliases: tuple[str, ...] = ()
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    limits: CarrierLimits = Field(default_factory=CarrierLimits)
    block_markers: tuple[str, ...] = ()
    batch_size: int = Field(default=1, ge=1)
    landing_settle_s: float = 2.0
    action_min_delay_s: float = 0.4
    action_max_delay_s: float = 1.2
    pre_submit_delay_s: float = 0.0
    inter_pro_delay_s: float = 0.0
    inter_batch_delay_s: float = 0.0
    response_timeout_s: float = 30.0
    idle_window_s: float = 2.0
    challenge_wait_s: float = 60.0
    consent_selectors: tuple[str, ...] = ()
    login: LoginConfig | None = None
    return_to_tracking_after_submit: bool = True
    retry_missing_individually: bool = True

    @field_validator("action_max_delay_s")
    @classmethod
    def _validate_delay_order(cls, value: float, info) -> float:
        minimum = info.data.get("action_min_delay_s", 0.0)
        if value < minimum:
            raise ValueError("action_max_delay_s must be >= action_min_delay_s")
        return value

    def matches_identifier(self, value: str) -> bool:
        target = value.strip().upper()
        return target in {self.code.upper(), *(alias.upper() for alias in self.aliases)}


def _chunks(items: list[TrackingJob], size: int) -> Iterator[list[TrackingJob]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


class BaseCarrier(ABC):
    """Self-contained carrier plugin combining scraping, parsing, and TMS payload mapping."""

    definition: ClassVar[CarrierDefinition]

    def __init__(
        self,
        runtime_config: CarrierConfig | None = None,
        debug_dir: str = "app/runtime/debug",
    ) -> None:
        self.runtime_config = runtime_config
        self.debug_dir = Path(debug_dir)
        self._diagnostic_index = 0
        self._chunk_api_records: list[tuple[CapturedResponse, str]] = []
        self._batch_started_at: float = 0.0

    @property
    def code(self) -> str:
        return self.definition.code

    @property
    def aliases(self) -> tuple[str, ...]:
        return self.definition.aliases

    @property
    def client_name(self) -> str:
        if self.runtime_config is not None:
            return str(self.runtime_config.customer_name or self.runtime_config.bill_to or "default")
        return "default"

    @property
    def tracking_url(self) -> str | None:
        return self.runtime_config.tracking_url if self.runtime_config is not None else None

    @property
    def browser_config(self) -> BrowserConfig:
        return self.definition.browser

    @property
    def effective_inter_pro_delay_s(self) -> float:
        base = self.definition.inter_pro_delay_s
        if self.runtime_config is not None and self.runtime_config.processing_delay:
            delay = float(self.runtime_config.processing_delay)
            if delay > 0:
                return max(base, delay)
        return base

    def format_pro(self, pro: str) -> str:
        """Format a backend PRO for entry into this carrier's tracking box."""
        return clean_pro(pro, strip_spaces_dashes=True)

    def normalize_pro(self, value: Any) -> str:
        """Normalize a PRO for matching between backend jobs and carrier JSON responses."""
        return clean_pro(value, strip_spaces_dashes=True).casefold()

    def classify_raw(self, raw: Any) -> tuple[CaptureOutcome, dict[str, Any]]:
        """Classify a captured JSON payload as found, not_found, or captured."""
        if isinstance(raw, list):
            return ("found" if raw else "not_found"), {"data_count": len(raw)}
        if isinstance(raw, dict):
            return "found", {"data_count": 1}
        return "captured", {}

    def record_pro_response(self, pro: str, raw: Any, result: ScrapeBatchResult) -> None:
        """Classify and record one PRO's captured JSON payload."""
        outcome, summary = self.classify_raw(raw)
        result.received[pro] = raw
        result.outcomes[pro] = outcome
        result.summaries[pro] = summary

    def record_api_response(self, response: CapturedResponse, ref: str) -> None:
        """Record a matched carrier portal API response for structured [API] logging."""
        records = getattr(self, "_chunk_api_records", None)
        if records is None:
            records = []
            self._chunk_api_records = records
        records.append((response, ref))

    def _emit_chunk_api_logs(self, pros: list[str], attempt_no: int) -> None:
        records = getattr(self, "_chunk_api_records", None) or []
        seen: set[tuple[str, str, int, str]] = set()
        fallback_ref = ",".join(pros) or "-"
        for resp, ref in records:
            endpoint = safe_endpoint(resp.url)
            method = (resp.method or "GET").upper()
            clean_ref = ref or fallback_ref
            dedupe_key = (method, endpoint, resp.status, clean_ref)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            failed = resp.status >= 400
            log_api(
                method=method,
                endpoint=endpoint,
                carrier=self.code,
                ref=clean_ref,
                http_status=resp.status,
                duration_ms=resp.duration_ms,
                attempt=attempt_no,
                status="FAILED" if failed else "SUCCESS",
                failure_kind="api_error" if failed else None,
                reason=f"HTTP {resp.status}" if failed else None,
                response_body=resp.json,
            )
        if isinstance(records, list):
            records.clear()

    def _job_tracking_url(self, jobs: list[TrackingJob]) -> str | None:
        return self.tracking_url or (jobs[0].carrier.tracking_url if jobs else None)

    async def _open_tracking_page(
        self,
        session: BrowserSession,
        tracking_url: str,
        secrets: list[str],
    ) -> None:
        nav_started = time.monotonic()
        async with traced_step(7, "navigate to tracking URL"):
            resp = await session.goto(tracking_url)
            final_url = safe_url(session.current_url() or "", secrets)
            page_title = ""
            status_code = getattr(resp, "status", None) if resp else 200
            try:
                page_title = await session.page.title() if hasattr(session, "page") else ""
            except Exception:
                pass

            page_text = ""
            try:
                if hasattr(session, "page"):
                    page_text = (await session.page.inner_text("body"))[:2000]
            except Exception:
                pass
            block_reason = check_block_page(page_text, final_url, status_code, page_title)
            block_markers = list(self.definition.block_markers) or None
            if await session.looks_blocked(block_markers):
                raise ChallengeError(f"carrier challenge detected: {block_reason or 'block marker match'}")

        await dismiss_consent(session, self.definition.consent_selectors or None)
        if self.runtime_config is not None:
            logged_in = await ensure_logged_in(
                session,
                carrier_code=self.code,
                user_name=self.runtime_config.user_name,
                password=self.runtime_config.password,
                tracking_url=tracking_url,
                login_config=self.definition.login,
                block_markers=list(self.definition.block_markers) or None,
                input_selector=getattr(self.definition, "input_selector", None),
                response_timeout_s=self.definition.response_timeout_s,
            )
            if logged_in:
                await dismiss_consent(session, self.definition.consent_selectors or None)
        if self.definition.landing_settle_s > 0:
            await asyncio.sleep(self.definition.landing_settle_s)

        post_login_url = safe_url(session.current_url() or tracking_url, secrets)
        log_website(
            carrier=self.code,
            url=safe_url(tracking_url, secrets),
            final_url=post_login_url or safe_url(tracking_url, secrets),
            http_status=status_code or 200,
            duration_ms=(time.monotonic() - nav_started) * 1000,
            attempt=1,
            status="SUCCESS",
        )

    async def _return_to_tracking(self, session: BrowserSession, tracking_url: str | None) -> None:
        if not self.definition.return_to_tracking_after_submit:
            return
        await return_to_url(
            session,
            tracking_url,
            consent_selectors=self.definition.consent_selectors or None,
            settle_s=min(self.definition.landing_settle_s, 1.0),
        )

    async def _record_failure(
        self,
        session: BrowserSession | None,
        exc: Exception,
        *,
        stage: str,
        default_step: str,
        pros_label: str,
        is_single_pro: bool,
        secrets: list[str],
        result: ScrapeBatchResult,
        pros_list: list[str] | None = None,
        tracking_url: str | None = None,
        attempt_no: int = 1,
        duration_ms: float | None = None,
        seen_failures: dict[tuple[str, str, str], dict[str, Any]] | None = None,
    ) -> None:
        pros_list = (
            list(pros_list)
            if pros_list is not None
            else [p.strip() for p in (pros_label or "").split(",") if p.strip()]
        )
        failed_step = getattr(exc, "failed_step", default_step)
        err_type = type(exc).__name__
        safe_msg = safe_error(exc, secrets)
        tb_summary = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-1000:]
        first_err = f"{err_type}@{failed_step}"

        block_markers = list(self.definition.block_markers) or None
        if session is not None and await session.looks_blocked(block_markers):
            exc = ChallengeError("carrier challenge detected")
            err_type = "ChallengeError"
            safe_msg = "carrier challenge detected"
            first_err = f"{err_type}@{failed_step}"

        if not result.first_error:
            result.failed_step = failed_step
            result.error_type = err_type
            result.error_message = safe_msg[:500]
            result.traceback_summary = tb_summary
            result.first_error = first_err

        failure_kind = classify_failure(exc, step=failed_step)
        reason = f"{err_type}: {safe_msg}" if safe_msg else err_type

        # Suppress duplicate identical chunk/fallback carrier-level error log lines within a batch,
        # while always keeping individual shipment failures tracked on result.errors.
        should_log = True
        if stage != "setup" and seen_failures is not None:
            sig = (failure_kind, failed_step, safe_msg)
            entry = seen_failures.get(sig)
            if entry is None:
                seen_failures[sig] = {"pros": list(pros_list), "reason": reason, "count": 1}
            else:
                entry["pros"].extend(pros_list)
                entry["count"] += 1
                should_log = False

        if should_log:
            if stage == "setup":
                log_website(
                    carrier=self.code,
                    url=safe_url(tracking_url or self.tracking_url or "", secrets),
                    status="FAILED",
                    attempt=attempt_no,
                    duration_ms=duration_ms,
                    failure_kind=failure_kind,
                    reason=reason,
                )
                log_pro_entry(
                    carrier=self.code,
                    pros=pros_list,
                    entry_status="NOT_ATTEMPTED",
                    submit_status="NOT_ATTEMPTED",
                    attempt=attempt_no,
                    failure_kind=failure_kind,
                    reason=f"website access failed ({reason})",
                )
            else:
                step_lower = (failed_step or "").lower()
                is_capture_failure = (
                    "wait for api response" in step_lower
                    or "parse response" in step_lower
                    or failure_kind == "response_capture_failure"
                )
                if is_capture_failure:
                    log_pro_entry(
                        carrier=self.code,
                        pros=pros_list,
                        entry_status="SUCCESS",
                        submit_status="SUCCESS",
                        attempt=attempt_no,
                        duration_ms=duration_ms,
                    )
                    api_endpoint = str(
                        getattr(self.definition, "response_url_pattern", None)
                        or safe_endpoint(tracking_url or "")
                    )
                    log_api(
                        method="XHR",
                        endpoint=api_endpoint,
                        carrier=self.code,
                        ref=pros_label,
                        http_status=None,
                        duration_ms=duration_ms,
                        attempt=attempt_no,
                        status="FAILED",
                        failure_kind=failure_kind,
                        reason=reason,
                    )
                else:
                    entry_failed = any(
                        kw in step_lower
                        for kw in ("input", "enter", "fill", "type", "login", "control", "setup")
                    )
                    log_pro_entry(
                        carrier=self.code,
                        pros=pros_list,
                        entry_status="FAILED" if entry_failed else "SUCCESS",
                        submit_status="NOT_ATTEMPTED" if entry_failed else "FAILED",
                        attempt=attempt_no,
                        duration_ms=duration_ms,
                        failure_kind=failure_kind,
                        reason=reason,
                    )

        if isinstance(getattr(self, "_chunk_api_records", None), list):
            self._chunk_api_records.clear()

        err_entry: dict[str, str] = {
            "type": err_type,
            "message": safe_msg,
            "failed_step": failed_step,
            "stage": stage,
        }
        err_entry["pro" if is_single_pro else "pros"] = pros_label
        result.errors.append(err_entry)

        if session is not None:
            try:
                page = getattr(session, "page", None)
                context = getattr(session, "context", None)
                if page:
                    await save_failure_artifacts(page, context, run_id_var.get() or "", self.code, failed_step)
            except Exception:
                pass
            self._diagnostic_index += 1
            await save_diagnostic(
                session,
                self.debug_dir,
                self.client_name,
                self.code,
                stage,
                self._diagnostic_index,
                secrets,
            )

    async def track_batch(self, provider: BrowserProvider, jobs: list[TrackingJob]) -> ScrapeBatchResult:
        """Run one carrier batch through browser lifecycle, chunking, retries, and diagnostics."""
        result = ScrapeBatchResult(requested=[job.search_value for job in jobs])
        if not jobs:
            return result

        config = jobs[0].carrier
        if self.runtime_config is None:
            self.runtime_config = config

        tracking_url = self._job_tracking_url(jobs)
        secrets = [
            value
            for value in (
                config.user_name,
                config.password.get_secret_value() if config.password else None,
            )
            if value
        ]
        session: BrowserSession | None = None
        seen_failures: dict[tuple[str, str, str], dict[str, Any]] = {}
        setup_started = time.monotonic()
        try:
            if not tracking_url:
                raise ValueError("carrier tracking URL is missing")

            client_var.set(self.client_name)
            carrier_var.set(self.code)
            session = await provider.open_session(session_key(self.client_name, self.code))
            await self._open_tracking_page(session, tracking_url, secrets)

            for chunk_index, chunk in enumerate(_chunks(jobs, self.definition.batch_size)):
                if chunk_index:
                    if self.definition.inter_batch_delay_s > 0:
                        await asyncio.sleep(self.definition.inter_batch_delay_s)
                    else:
                        await human_delay(
                            self.definition.action_min_delay_s,
                            self.definition.action_max_delay_s,
                        )
                pros = [job.search_value for job in chunk]
                self._chunk_api_records = []
                chunk_started = time.monotonic()
                try:
                    await self.scrape_chunk(session, chunk, result)
                    log_pro_entry(
                        carrier=self.code,
                        pros=pros,
                        entry_status="SUCCESS",
                        submit_status="SUCCESS",
                        attempt=1,
                        duration_ms=(time.monotonic() - chunk_started) * 1000,
                    )
                    self._emit_chunk_api_logs(pros, attempt_no=1)
                except Exception as exc:
                    await self._record_failure(
                        session,
                        exc,
                        stage="chunk",
                        default_step="chunk_submit",
                        pros_label=",".join(pros),
                        pros_list=pros,
                        is_single_pro=False,
                        secrets=secrets,
                        result=result,
                        tracking_url=tracking_url,
                        attempt_no=1,
                        duration_ms=(time.monotonic() - chunk_started) * 1000,
                        seen_failures=seen_failures,
                    )
                finally:
                    await self._return_to_tracking(session, tracking_url)

                if self.definition.retry_missing_individually:
                    received_keys = {self.normalize_pro(key) for key in result.received}
                    for job in chunk:
                        if self.normalize_pro(job.search_value) in received_keys:
                            continue
                        await human_delay(
                            self.definition.action_min_delay_s,
                            self.definition.action_max_delay_s,
                        )
                        self._chunk_api_records = []
                        retry_started = time.monotonic()
                        try:
                            await self.scrape_chunk(session, [job], result)
                            log_pro_entry(
                                carrier=self.code,
                                pros=[job.search_value],
                                entry_status="SUCCESS",
                                submit_status="SUCCESS",
                                attempt=2,
                                duration_ms=(time.monotonic() - retry_started) * 1000,
                            )
                            self._emit_chunk_api_logs([job.search_value], attempt_no=2)
                        except Exception as exc:
                            await self._record_failure(
                                session,
                                exc,
                                stage="fallback",
                                default_step="fallback_submit",
                                pros_label=job.search_value,
                                pros_list=[job.search_value],
                                is_single_pro=True,
                                secrets=secrets,
                                result=result,
                                tracking_url=tracking_url,
                                attempt_no=2,
                                duration_ms=(time.monotonic() - retry_started) * 1000,
                                seen_failures=seen_failures,
                            )
                        finally:
                            await self._return_to_tracking(session, tracking_url)
        except Exception as exc:
            await self._record_failure(
                session,
                exc,
                stage="setup",
                default_step="batch_setup",
                pros_label=",".join(result.requested),
                pros_list=list(result.requested),
                is_single_pro=False,
                secrets=secrets,
                result=result,
                tracking_url=tracking_url,
                attempt_no=1,
                duration_ms=(time.monotonic() - setup_started) * 1000,
            )
        finally:
            if session is not None:
                try:
                    await session.close()
                except Exception:
                    pass

        received_keys = {self.normalize_pro(key) for key in result.received}
        # Drop transient chunk errors when every PRO in that chunk recovered on retry.
        unrecovered_errors: list[dict[str, str]] = []
        for err in result.errors:
            if err.get("stage") == "chunk":
                chunk_pros = [p for p in (err.get("pros") or "").split(",") if p]
                if chunk_pros and all(self.normalize_pro(p) in received_keys for p in chunk_pros):
                    continue
            unrecovered_errors.append(err)
        result.errors = unrecovered_errors
        if not result.errors:
            result.failed_step = None
            result.error_type = None
            result.error_message = None
            result.traceback_summary = None
            result.first_error = None
        else:
            first = result.errors[0]
            result.failed_step = first.get("failed_step")
            result.error_type = first.get("type")
            result.error_message = (first.get("message") or "")[:500]
            result.first_error = f"{result.error_type}@{result.failed_step}"

        result.missing = [
            pro for pro in result.requested if self.normalize_pro(pro) not in received_keys
        ]
        for pro in result.missing:
            if pro not in result.outcomes:
                if result.errors or result.failed_step:
                    result.outcomes[pro] = "error"
                    result.summaries[pro] = {
                        "error_type": result.error_type
                        or (result.errors[0]["type"] if result.errors else "Error"),
                        "error_message": result.error_message
                        or (result.errors[0]["message"] if result.errors else "scrape error"),
                        "failed_step": result.failed_step or "scrape",
                    }
                else:
                    result.outcomes[pro] = "missing"
                    result.summaries[pro] = {"error_message": "no carrier JSON captured for PRO"}

        return result

    @abstractmethod
    async def scrape_chunk(
        self,
        session: BrowserSession,
        chunk: list[TrackingJob],
        result: ScrapeBatchResult,
    ) -> None:
        """Enter PROs for one chunk, submit, capture JSON responses, and record them in `result`."""

    @abstractmethod
    def parse_response(self, raw: Any, job: TrackingJob) -> TrackingResult:
        """Convert one raw carrier JSON response into canonical TrackingResult."""

    def build_activity_payload(
        self,
        job: TrackingJob,
        result: TrackingResult | None,
        ctx: ActivityContext,
    ) -> CarrierActivityPayload:
        """Build the validated TMS AddCarrierActivity Pydantic payload for this carrier."""
        return build_activity_payload(job, result, ctx)
