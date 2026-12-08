"""Publish scraped carrier results as validated Pydantic TMS payloads (one POST per housebill)."""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Any

from app.backend.client import ActivityPostResult
from app.carriers.base import BaseCarrier
from app.core.scrape_log import log_scrape_result, log_tms_result
from app.logging_setup import classify_failure
from app.models import ScrapeBatchResult, TrackingJob, TrackingResult
from app.tms.payload import (
    SCRAPE_ERROR,
    SCRAPE_MAP_FAILED,
    SCRAPE_NO_RESPONSE,
    SCRAPE_NOT_FOUND,
    SCRAPE_OK,
    ActivityContext,
    backend_ml_status,
)


def _normalize_post_result(api_result: Any) -> ActivityPostResult:
    """Accept ActivityPostResult, legacy dict responses, or None from test doubles."""
    if isinstance(api_result, ActivityPostResult):
        return api_result
    if api_result is None:
        return ActivityPostResult(ok=True, status_code=None, body="")
    if isinstance(api_result, dict):
        body = api_result.get("body", "")
        status_code = api_result.get("status_code")
        ok = bool(api_result.get("ok", True))
        if ok and isinstance(body, dict) and (
            body.get("isSuccess") is False
            or body.get("success") is False
            or body.get("isError") is True
        ):
            reason = str(body.get("error") or body.get("errorMessage") or body.get("message") or body)[:500]
            return ActivityPostResult(ok=False, status_code=status_code, body=body, error_message=reason)
        return ActivityPostResult(ok=ok, status_code=status_code, body=body)
    return ActivityPostResult(ok=True, status_code=None, body=api_result)


async def publish_batch(
    settings,
    backend,
    carrier: BaseCarrier,
    jobs: list[TrackingJob],
    run_id: str,
    outcome: ScrapeBatchResult,
) -> dict[str, int]:
    """Parse each job via the carrier mapper, validate the TMS payload, and POST to backend."""
    stats = {"posted": 0, "skipped": 0, "failed": 0}
    if not jobs:
        return stats

    batch_start = datetime.now(timezone.utc)
    post = getattr(backend, "add_carrier_activity", None)
    post_errors = (
        getattr(settings, "post_errors_to_tms", False)
        or os.environ.get("POST_ERRORS_TO_TMS", "false").lower() in ("true", "1", "yes")
    )

    # Track carrier-level identical error jobs when post_errors=False so repeated failures
    # are logged once with an affected-shipments summary instead of N identical lines.
    error_groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    non_error_items: list[dict[str, Any]] = []

    for job in jobs:
        ml_end = datetime.now(timezone.utc)
        raw = outcome.received.get(job.search_value)
        outcome_type = outcome.outcomes.get(job.search_value, "missing")
        summary = outcome.summaries.get(job.search_value, {})
        housebill = str(job.shipment.housebill or "")
        pro = str(job.search_value or "")

        if outcome_type == "error":
            failed_step = str(summary.get("failed_step") or outcome.failed_step or "scrape")
            err_type = str(summary.get("error_type") or outcome.error_type or "ScrapeError")
            err_msg = str(summary.get("error_message") or outcome.error_message or "scrape error")
            failure_kind = classify_failure(f"{err_type}: {err_msg}", step=failed_step)

            if not post_errors:
                group_key = (err_type, failed_step, err_msg, failure_kind)
                error_groups.setdefault(group_key, []).append(
                    {"housebill": housebill, "pro": pro}
                )
                stats["skipped"] += 1
                continue

            reason = f"{err_type}: {err_msg} @{failed_step}"
            log_scrape_result(
                carrier_code=carrier.code,
                pro=pro,
                housebill=housebill,
                outcome="ERROR",
                failure_kind=failure_kind,
                reason=reason,
            )
            non_error_items.append(
                {
                    "job": job,
                    "housebill": housebill,
                    "pro": pro,
                    "ml_end": ml_end,
                    "outcome_type": outcome_type,
                    "scrape_outcome": SCRAPE_ERROR,
                    "result": None,
                    "ml_log": f"outcome=error; failed at {failed_step}: {err_msg}",
                    "ml_error": reason[:500],
                    "summary": summary,
                }
            )
            continue

        result: TrackingResult | None = None
        scrape_outcome = SCRAPE_OK
        ml_log = "tracking scrape completed"
        ml_error = ""

        if raw is None:
            scrape_outcome = SCRAPE_NO_RESPONSE
            ml_log = f"outcome=missing; no carrier JSON captured for PRO {job.search_value}"
            ml_error = (
                summary.get("error_message")
                or "outcome=missing; carrier response returned no data for PRO"
            )
            # Scraping never produced a carrier payload; classify as ERROR, never NOT_FOUND.
            log_scrape_result(
                carrier_code=carrier.code,
                pro=pro,
                housebill=housebill,
                outcome="ERROR",
                failure_kind="response_capture_failure",
                reason=ml_error,
            )
        elif outcome_type == "not_found":
            scrape_outcome = SCRAPE_NOT_FOUND
            reason = summary.get("error_message") or "carrier reported shipment not found"
            ml_error = reason
            ml_log = f"outcome=not_found; {reason}"
            try:
                result = carrier.parse_response(raw, job)
                log_scrape_result(
                    carrier_code=carrier.code,
                    pro=pro,
                    housebill=housebill,
                    outcome="NOT_FOUND",
                    result=result,
                    reason=reason,
                )
            except Exception as exc:
                scrape_outcome = SCRAPE_MAP_FAILED
                ml_log = "mapping failed for not-found payload"
                ml_error = f"{type(exc).__name__}: {exc}"
                log_scrape_result(
                    carrier_code=carrier.code,
                    pro=pro,
                    housebill=housebill,
                    outcome="ERROR",
                    raw=raw,
                    failure_kind="api_error",
                    reason=ml_error,
                )
        else:
            try:
                result = carrier.parse_response(raw, job)
                ml_log = f"outcome={outcome_type}; status={result.status}"
                log_scrape_result(
                    carrier_code=carrier.code,
                    pro=pro,
                    housebill=housebill,
                    outcome="FOUND",
                    result=result,
                )
            except Exception as exc:
                scrape_outcome = SCRAPE_MAP_FAILED
                ml_log = "mapping failed"
                ml_error = f"{type(exc).__name__}: {exc}"
                log_scrape_result(
                    carrier_code=carrier.code,
                    pro=pro,
                    housebill=housebill,
                    outcome="ERROR",
                    raw=raw,
                    failure_kind="api_error",
                    reason=ml_error,
                )

        non_error_items.append(
            {
                "job": job,
                "housebill": housebill,
                "pro": pro,
                "ml_end": ml_end,
                "outcome_type": outcome_type,
                "scrape_outcome": scrape_outcome,
                "result": result,
                "ml_log": ml_log,
                "ml_error": ml_error,
                "summary": summary,
            }
        )

    for (err_type, failed_step, err_msg, failure_kind), entries in error_groups.items():
        reason = f"{err_type}: {err_msg} @{failed_step}"
        if len(entries) == 1:
            single = entries[0]
            log_scrape_result(
                carrier_code=carrier.code,
                pro=single["pro"],
                housebill=single["housebill"],
                outcome="ERROR",
                failure_kind=failure_kind,
                reason=reason,
            )
            log_tms_result(
                carrier_code=carrier.code,
                housebill=single["housebill"],
                pro=single["pro"],
                post_status="SKIPPED",
                reason=f"scrape failed ({reason})",
            )
        else:
            affected_pairs = [f"{e['housebill']}:{e['pro']}" for e in entries]
            log_scrape_result(
                carrier_code=carrier.code,
                pro=f"{len(entries)}_shipments",
                housebill="MULTIPLE",
                outcome="ERROR",
                affected=affected_pairs,
                count=len(entries),
                failure_kind=failure_kind,
                reason=reason,
            )
            log_tms_result(
                carrier_code=carrier.code,
                housebill="MULTIPLE",
                pro=f"{len(entries)}_shipments",
                post_status="SKIPPED",
                affected=affected_pairs,
                count=len(entries),
                reason=f"scrape failed ({reason})",
            )

    for item in non_error_items:
        job = item["job"]
        result = item["result"]
        scrape_outcome = item["scrape_outcome"]
        ml_status = backend_ml_status(scrape_outcome)
        ctx = ActivityContext(
            outcome=item["outcome_type"],
            ml_start=batch_start,
            ml_end=item["ml_end"],
            ml_status=ml_status,
            ml_log=item["ml_log"],
            ml_error=item["ml_error"],
            summary=item["summary"],
        )
        payload = carrier.build_activity_payload(job, result, ctx).to_wire_dict()
        payload_housebill = str(payload.get("housebill") or item["housebill"])
        payload_pro = str(payload.get("proNumber") or item["pro"])

        if settings.dry_run:
            stats["skipped"] += 1
            log_tms_result(
                carrier_code=carrier.code,
                housebill=payload_housebill,
                pro=payload_pro,
                post_status="SKIPPED",
                payload=payload,
                result=result,
                ml_status=ml_status,
                reason="dry_run enabled",
            )
            continue

        if post is None:
            stats["skipped"] += 1
            log_tms_result(
                carrier_code=carrier.code,
                housebill=payload_housebill,
                pro=payload_pro,
                post_status="SKIPPED",
                payload=payload,
                result=result,
                ml_status=ml_status,
                reason="backend does not implement add_carrier_activity",
            )
            continue

        post_started = time.monotonic()
        try:
            post_result = _normalize_post_result(await post(payload))
            post_duration_ms = (
                post_result.duration_ms
                if post_result.duration_ms is not None
                else (time.monotonic() - post_started) * 1000
            )
            if not post_result.ok:
                stats["failed"] += 1
                err_reason = str(
                    post_result.error_message or post_result.body or "rejected by backend"
                )[:500]
                log_tms_result(
                    carrier_code=carrier.code,
                    housebill=payload_housebill,
                    pro=payload_pro,
                    post_status="FAILED",
                    payload=payload,
                    result=result,
                    ml_status=ml_status,
                    http_status=post_result.status_code,
                    duration_ms=post_duration_ms,
                    response_body=post_result.body,
                    failure_kind=classify_failure(err_reason, http_status=post_result.status_code),
                    reason=err_reason,
                )
                continue
            stats["posted"] += 1
            log_tms_result(
                carrier_code=carrier.code,
                housebill=payload_housebill,
                pro=payload_pro,
                post_status="SUCCESS",
                payload=payload,
                result=result,
                ml_status=ml_status,
                http_status=post_result.status_code,
                duration_ms=post_duration_ms,
                response_body=post_result.body,
            )
        except Exception as exc:
            stats["failed"] += 1
            log_tms_result(
                carrier_code=carrier.code,
                housebill=payload_housebill,
                pro=payload_pro,
                post_status="FAILED",
                payload=payload,
                result=result,
                ml_status=ml_status,
                duration_ms=(time.monotonic() - post_started) * 1000,
                failure_kind=classify_failure(exc),
                reason=f"{type(exc).__name__}: {exc}",
            )

    return stats
