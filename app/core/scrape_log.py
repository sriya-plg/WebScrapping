"""Human-readable scrape capture and TMS payload logging."""
from __future__ import annotations

import json
import logging
from typing import Any

from app.logging_setup import log
from app.models import TrackingResult

logger = logging.getLogger(__name__)


def json_preview(value: Any, max_chars: int = 2000) -> str:
    try:
        text = json.dumps(value, default=str, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        text = str(value)
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n... (+{len(text) - max_chars} chars truncated)"


def extracted_summary(result: TrackingResult | None) -> dict[str, Any]:
    if result is None:
        return {}
    return {
        "status": result.status,
        "raw_status": result.raw_status,
        "delivered": result.delivered,
        "origin": result.origin,
        "destination": result.destination,
        "pickup_date": result.pickup_date,
        "delivery_date": result.delivery_date,
        "eta": result.eta,
        "pieces": result.pieces,
        "weight": result.weight,
        "service_level": result.service_level,
        "pod_name": result.pod_name,
        "pod_datetime": result.pod_datetime,
        "events": len(result.events),
    }


def log_scrape_and_tms(
    *,
    housebill: str,
    pro: str,
    scrape_outcome: str,
    raw: Any,
    result: TrackingResult | None,
    payload: dict[str, Any],
    scrape_max_chars: int = 20000,
) -> None:
    """Log carrier scrape JSON followed by the validated AddCarrierActivity payload."""
    log(
        logger,
        logging.INFO,
        "scrape capture + TMS payload",
        housebill=housebill,
        pro=pro,
        scrape_outcome=scrape_outcome,
        bill_to=payload.get("billTo"),
        carrier_code=payload.get("carrierCode"),
        mapped=extracted_summary(result),
        event_count=len(payload.get("events") or []),
        payload_keys=list(payload.keys()),
    )
    scrape_text = (
        json_preview(raw, max_chars=scrape_max_chars)
        if raw is not None
        else "(no JSON captured)"
    )
    logger.info(
        "--- scrape capture housebill=%s pro=%s ---\n%s\n--- end scrape capture ---",
        housebill,
        pro,
        scrape_text,
    )
    logger.info(
        "--- TMS payload (AddCarrierActivity) housebill=%s pro=%s ---\n%s\n--- end TMS payload ---",
        housebill,
        pro,
        json.dumps(payload, indent=2, default=str, ensure_ascii=False),
    )
