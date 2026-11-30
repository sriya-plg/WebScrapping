"""Publish scraped carrier results as validated Pydantic TMS payloads (one POST per housebill)."""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

from app.backend.client import ActivityPostResult
from app.carriers.base import BaseCarrier
from app.core.scrape_log import log_scrape_and_tms
from app.logging_setup import log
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

logger = logging.getLogger(__name__)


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
    if post is None and not settings.dry_run:
        log(logger, logging.WARNING, "backend does not implement add_carrier_activity")
        stats["skipped"] = len(jobs)
        return stats

    post_errors = (
        getattr(settings, "post_errors_to_tms", False)
        or os.environ.get("POST_ERRORS_TO_TMS", "false").lower() in ("true", "1", "yes")
    )

    for job in jobs:
        ml_end = datetime.now(timezone.utc)
        raw = outcome.received.get(job.search_value)
        outcome_type = outcome.outcomes.get(job.search_value, "missing")
        summary = outcome.summaries.get(job.search_value, {})

        result: TrackingResult | None = None
        scrape_outcome = SCRAPE_OK
        ml_log = "tracking scrape completed"
        ml_error = ""

        if outcome_type == "error":
            failed_step = summary.get("failed_step") or outcome.failed_step or "scrape"
            err_type = summary.get("error_type") or outcome.error_type or "ScrapeError"
            err_msg = summary.get("error_message") or outcome.error_message or "scrape error"

            if not post_errors:
                logger.warning(
                    "skipping TMS post, scrape error | housebill=%s pro=%s error=%s failed_step=%s",
                    job.shipment.housebill,
                    job.search_value,
                    err_type,
                    failed_step,
                )
                stats["skipped"] += 1
                continue

            scrape_outcome = SCRAPE_ERROR
            ml_log = f"outcome=error; failed at {failed_step}: {err_msg}"
            ml_error = f"{err_type}: {err_msg} @{failed_step}"[:500]
        elif raw is None:
            scrape_outcome = SCRAPE_NO_RESPONSE
            ml_log = f"outcome=missing; no carrier JSON captured for PRO {job.search_value}"
            ml_error = (
                summary.get("error_message")
                or "outcome=missing; carrier response returned no data for PRO"
            )
        elif outcome_type == "not_found":
            scrape_outcome = SCRAPE_NOT_FOUND
            reason = summary.get("error_message") or "carrier reported shipment not found"
            ml_error = reason
            ml_log = f"outcome=not_found; {reason}"
            try:
                result = carrier.parse_response(raw, job)
            except Exception as exc:
                scrape_outcome = SCRAPE_MAP_FAILED
                ml_log = "mapping failed for not-found payload"
                ml_error = f"{type(exc).__name__}: {exc}"
        else:
            try:
                result = carrier.parse_response(raw, job)
                ml_log = f"outcome={outcome_type}; status={result.status}"
            except Exception as exc:
                scrape_outcome = SCRAPE_MAP_FAILED
                ml_log = "mapping failed"
                ml_error = f"{type(exc).__name__}: {exc}"
                log(
                    logger,
                    logging.WARNING,
                    "AddCarrierActivity mapping failed",
                    housebill=job.shipment.housebill,
                    pro=job.search_value,
                    error=ml_error,
                )

        ml_status = backend_ml_status(scrape_outcome)
        ctx = ActivityContext(
            outcome=outcome_type,
            ml_start=batch_start,
            ml_end=ml_end,
            ml_status=ml_status,
            ml_log=ml_log,
            ml_error=ml_error,
            summary=summary,
        )
        payload = carrier.build_activity_payload(job, result, ctx).to_wire_dict()

        log_scrape_and_tms(
            housebill=str(payload.get("housebill") or job.shipment.housebill or ""),
            pro=str(payload.get("proNumber") or job.search_value or ""),
            scrape_outcome=scrape_outcome,
            raw=raw,
            result=result,
            payload=payload,
        )

        if settings.dry_run:
            stats["skipped"] += 1
            log(
                logger,
                logging.INFO,
                "dry run: AddCarrierActivity not posted",
                housebill=job.shipment.housebill,
                pro=job.search_value,
            )
            continue

        try:
            post_result = _normalize_post_result(await post(payload))
            if not post_result.ok:
                stats["failed"] += 1
                log(
                    logger,
                    logging.ERROR,
                    "AddCarrierActivity rejected",
                    housebill=job.shipment.housebill,
                    pro=job.search_value,
                    http_status=post_result.status_code,
                    response=str(post_result.error_message or post_result.body)[:500],
                )
                continue
            stats["posted"] += 1
            log(
                logger,
                logging.INFO,
                "AddCarrierActivity posted",
                housebill=job.shipment.housebill,
                pro=job.search_value,
                bill_to=payload.get("billTo"),
                ml_status=ml_status,
                http_status=post_result.status_code,
            )
        except Exception as exc:
            stats["failed"] += 1
            log(
                logger,
                logging.ERROR,
                "AddCarrierActivity failed",
                housebill=job.shipment.housebill,
                pro=job.search_value,
                error=f"{type(exc).__name__}: {exc}",
            )

    if settings.dry_run:
        log(logger, logging.INFO, "dry-run: would post AddCarrierActivity", count=stats["skipped"])
    return stats
