"""Pure Python National Delivery Systems (TM4Web) JSON -> TrackingResult -> CarrierActivityPayload mapping."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.carriers.national.config import NATIONAL_CONFIG
from app.carriers.shared.parsing import (
    clean_pro,
    first_non_empty,
    parse_loose_datetime,
    status_from_text,
)
from app.models import TrackingEvent, TrackingJob, TrackingResult
from app.tms.payload import (
    ActivityContext,
    CarrierActivityPayload,
    build_activity_payload,
)


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _compose_city_state(city: Any, state: Any) -> str | None:
    parts = [part for part in (_clean_str(city), _clean_str(state)) if part]
    return ", ".join(parts) if parts else None


def _parse_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _parse_int(value: Any) -> int | None:
    parsed = _parse_float(value)
    return int(round(parsed)) if parsed is not None else None


def _sum_details(tldtl: Any) -> tuple[int | None, float | None]:
    if not isinstance(tldtl, list) or not tldtl:
        return None, None
    total_pieces = 0
    has_pieces = False
    total_weight = 0.0
    has_weight = False
    for item in tldtl:
        if not isinstance(item, dict):
            continue
        pieces = _parse_int(item.get("PIECES"))
        if pieces is not None:
            total_pieces += pieces
            has_pieces = True
        weight = _parse_float(item.get("WEIGHT"))
        if weight is not None:
            total_weight += weight
            has_weight = True
    return (total_pieces if has_pieces else None), (round(total_weight, 4) if has_weight else None)


def _timestamp_sort_key(ts: str | None) -> tuple[int, float | str]:
    if ts:
        try:
            dt = datetime.fromisoformat(ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return (1, dt.timestamp())
        except ValueError:
            pass
    return (0, ts or "")


def _parse_national_events(odrstat: Any) -> list[TrackingEvent]:
    if not isinstance(odrstat, list):
        return []
    events: list[TrackingEvent] = []
    for item in odrstat:
        if not isinstance(item, dict):
            continue
        raw_ts = _clean_str(item.get("OS_CHANGED"))
        timestamp = parse_loose_datetime(raw_ts) if raw_ts else None
        code = _clean_str(item.get("OS_STATUS_CODE"))
        short_desc = _clean_str(item.get("S_SHORT_DESCRIPTION"))
        comment = _clean_str(item.get("OS_STAT_COMMENT"))
        if short_desc and comment:
            description = f"{short_desc} - {comment}"
        else:
            description = first_non_empty(short_desc, comment, code)
        events.append(
            TrackingEvent(
                timestamp=timestamp,
                code=first_non_empty(code, short_desc),
                status=first_non_empty(short_desc, code),
                description=description,
            )
        )
    return events


def _resolve_reference(tlorder: dict[str, Any], trace_rows: Any, job: TrackingJob) -> str:
    target = clean_pro(job.search_value, strip_spaces_dashes=True).casefold()
    trace_numbers: list[str] = []
    if isinstance(trace_rows, list):
        for row in trace_rows:
            if not isinstance(row, dict):
                continue
            num = _clean_str(row.get("TRACE_NUMBER"))
            if num:
                trace_numbers.append(num)
                if clean_pro(num, strip_spaces_dashes=True).casefold() == target:
                    return num
    bill_number = _clean_str(tlorder.get("BILL_NUMBER"))
    if bill_number and clean_pro(bill_number, strip_spaces_dashes=True).casefold() == target:
        return bill_number
    return str(first_non_empty(*(trace_numbers[:1]), bill_number, job.search_value) or job.search_value)


def parse_national_response(raw: Any, job: TrackingJob) -> TrackingResult:
    """Parse one TM4Web `func=BillDetails` (or `NO_RESULTS`) JSON response into TrackingResult."""
    root = raw if isinstance(raw, dict) else {}
    if root.get("NO_RESULTS"):
        return TrackingResult(
            reference=job.search_value,
            ref_type="BOL",
            carrier_code=NATIONAL_CONFIG.code,
            bill_to=str(job.carrier.bill_to),
            status="UNKNOWN",
            delivered=False,
            raw=root,
        )

    tlorder = root.get("TLORDER") if isinstance(root.get("TLORDER"), dict) else {}
    events = _parse_national_events(root.get("ODRSTAT"))
    reference = _resolve_reference(tlorder, root.get("TRACE"), job)

    actual_delivery_raw = _clean_str(tlorder.get("ACTUAL_DELIVERY"))
    pod_signed_on_raw = _clean_str(tlorder.get("POD_SIGNED_ON"))
    delivery_raw = first_non_empty(pod_signed_on_raw, actual_delivery_raw)
    delivery_dt = parse_loose_datetime(delivery_raw) if delivery_raw else None

    pickup_raw = first_non_empty(
        _clean_str(tlorder.get("ACTUAL_PICKUP")),
        _clean_str(tlorder.get("PICK_UP_BY")),
    )
    pickup_dt = parse_loose_datetime(pickup_raw) if pickup_raw else None

    eta_raw = first_non_empty(
        _clean_str(tlorder.get("DELIVER_BY_END")),
        _clean_str(tlorder.get("DELIVER_BY")),
    )
    eta = parse_loose_datetime(eta_raw) if eta_raw else None

    pod_name = first_non_empty(
        _clean_str(tlorder.get("POD_SIGNED_BY")),
        _clean_str(tlorder.get("SIGNED_BY")),
    )

    origin = first_non_empty(
        _compose_city_state(tlorder.get("ORIGCITY"), tlorder.get("ORIGPROV")),
        _clean_str(tlorder.get("ORIGNAME")),
    )
    destination = first_non_empty(
        _compose_city_state(tlorder.get("DESTCITY"), tlorder.get("DESTPROV")),
        _clean_str(tlorder.get("DESTNAME")),
    )
    pieces, weight = _sum_details(root.get("TLDTL"))
    service_level = _clean_str(tlorder.get("SERVICE_LEVEL"))

    latest_event = max(events, key=lambda ev: _timestamp_sort_key(ev.timestamp)) if events else None
    raw_status = first_non_empty(
        _clean_str(tlorder.get("CURRENT_STATUS")),
        latest_event.status if latest_event else None,
        latest_event.code if latest_event else None,
        "Delivered" if delivery_dt else None,
    )

    status = status_from_text(raw_status, NATIONAL_CONFIG.status_map)
    if status == "UNKNOWN" and latest_event is not None:
        status = status_from_text(
            " ".join(part for part in (latest_event.code, latest_event.status, latest_event.description) if part),
            NATIONAL_CONFIG.status_map,
        )
    if delivery_dt is not None and status != "EXCEPTION":
        status = "DELIVERED"

    return TrackingResult(
        reference=reference,
        ref_type="BOL",
        carrier_code=NATIONAL_CONFIG.code,
        bill_to=str(job.carrier.bill_to),
        status=status,
        raw_status=raw_status,
        delivered=status == "DELIVERED",
        pickup_date=pickup_dt,
        delivery_date=delivery_dt,
        eta=eta,
        origin=origin,
        destination=destination,
        pieces=pieces,
        weight=weight,
        service_level=service_level,
        pod_name=pod_name,
        pod_datetime=delivery_dt,
        events=events,
        raw=root,
    )


def build_national_activity(
    job: TrackingJob,
    result: TrackingResult | None,
    ctx: ActivityContext,
) -> CarrierActivityPayload:
    """Build validated AddCarrierActivity payload with National Delivery POD semantics."""
    return build_activity_payload(
        job,
        result,
        ctx,
        pod_datetime_source_only=True,
    )
