"""Structured logging helpers for [SCRAPE] extracted content and [TMS] payloads."""
from __future__ import annotations

import json
from typing import Any

from app.logging_setup import log_scrape, log_tms
from app.models import TrackingResult


def json_preview(value: Any, max_chars: int = 2000) -> str:
    try:
        text = json.dumps(value, default=str, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        text = str(value)
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n... (+{len(text) - max_chars} chars truncated)"


def _format_latest_event(result: TrackingResult) -> str | None:
    if not result.events:
        return None
    ev = result.events[0]
    if hasattr(ev, "model_dump"):
        data = ev.model_dump(exclude_none=True)
    elif isinstance(ev, dict):
        data = ev
    else:
        return str(ev)
    parts = [
        str(data.get("timestamp") or "").strip(),
        str(data.get("status") or data.get("description") or "").strip(),
        str(data.get("location") or "").strip(),
    ]
    summary = " | ".join(p for p in parts if p)
    return summary[:160] if summary else None


def _summarize_response_body(body: Any) -> str | None:
    if body in (None, ""):
        return None
    if isinstance(body, dict):
        parts = []
        for k in ("isSuccess", "success", "isError", "message", "error", "errorMessage"):
            if k in body and body[k] not in (None, ""):
                parts.append(f"{k}={body[k]}")
        if parts:
            return ", ".join(parts)[:180]
    text = str(body).strip()
    return text[:180] if text else None


def _sanitize_raw_preview(raw: Any) -> Any:
    """Keep concise non-HTML preview when parsing failed so diagnostics remain clear."""
    if raw is None:
        return None
    if isinstance(raw, str):
        lowered = raw.lstrip()[:200].lower()
        if "<html" in lowered or "<!doctype" in lowered or len(raw) > 2000:
            return "(raw HTML/page text omitted)"
        return raw
    if isinstance(raw, dict):
        return {
            k: v
            for k, v in raw.items()
            if str(k).lower() not in ("html", "raw_html", "page_html", "body_html")
        }
    return raw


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


def build_scrape_content(result: TrackingResult | None, raw: Any = None) -> dict[str, Any]:
    """Build concise formatted tracking content (extracted fields + events, no bloated HTML/raw dump)."""
    if result is None:
        preview = _sanitize_raw_preview(raw)
        return {"raw_preview": preview} if preview is not None else {}

    content: dict[str, Any] = {
        "tracking_status": result.status,
        "delivered": result.delivered,
        "events_count": len(result.events),
    }
    if result.raw_status and result.raw_status != result.status:
        content["raw_status"] = result.raw_status
    for attr in (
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
    ):
        val = getattr(result, attr, None)
        if val not in (None, ""):
            content[attr] = val
    latest = _format_latest_event(result)
    if latest:
        content["latest_event"] = latest
    if result.events:
        content["events"] = [
            ev.model_dump(exclude_none=True) if hasattr(ev, "model_dump") else ev
            for ev in result.events
        ]
    if result.notes:
        content["notes"] = list(result.notes)
    return content


def log_scrape_result(
    *,
    carrier_code: str,
    pro: str,
    housebill: str,
    outcome: str,
    result: TrackingResult | None = None,
    raw: Any = None,
    affected: list[str] | None = None,
    count: int | None = None,
    failure_kind: str | None = None,
    reason: str | None = None,
) -> None:
    """Emit [SCRAPE] log for one shipment or a summarized carrier-level failure."""
    content = build_scrape_content(result, raw=raw)
    log_scrape(
        carrier=carrier_code,
        pro=pro,
        housebill=housebill,
        outcome=outcome,
        content=content or None,
        affected=affected,
        count=count,
        failure_kind=failure_kind,
        reason=reason,
    )


def log_tms_result(
    *,
    carrier_code: str,
    housebill: str,
    pro: str,
    post_status: str,
    payload: dict[str, Any] | None = None,
    result: TrackingResult | None = None,
    ml_status: int | None = None,
    http_status: int | None = None,
    duration_ms: float | None = None,
    response_body: Any = None,
    affected: list[str] | None = None,
    count: int | None = None,
    failure_kind: str | None = None,
    reason: str | None = None,
) -> None:
    """Emit [TMS] log for a TMS submission outcome with exact payload once."""
    log_tms(
        carrier=carrier_code,
        housebill=housebill,
        pro=pro,
        post_status=post_status,
        payload=payload,
        http_status=http_status,
        duration_ms=duration_ms,
        ml_status=ml_status,
        tracking_status=result.status if result is not None else None,
        events_count=len(result.events) if result is not None else None,
        response_summary=_summarize_response_body(response_body),
        affected=affected,
        count=count,
        failure_kind=failure_kind,
        reason=reason,
    )
