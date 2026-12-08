"""Pure Python e-Courier (5th Dimension Logistix) JSON -> TrackingResult -> CarrierActivityPayload."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from app.carriers.fifth_dimension.config import FIFTH_DIMENSION_CONFIG
from app.carriers.shared.bill_to import resolve_job_bill_to
from app.carriers.shared.parsing import (
    compose_city_state,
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

_ADDR_CITY_STATE_RE = re.compile(
    r",\s*([^,]+?)\s*,\s*([A-Za-z]{2})(?:\s*,|\s+\d{5})",
)
_TZ_SUFFIX_RE = re.compile(r"\s+(ET|EST|EDT|CT|CST|CDT|MT|MST|MDT|PT|PST|PDT)\b", re.IGNORECASE)
_DELIVERED_PREFIX_RE = re.compile(r"delivered\s+on\s+(.+)$", re.IGNORECASE)


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _attr(obj: dict[str, Any], *names: str) -> Any:
    """Read an e-Courier field checking both `@Field` (GetJsonOrder) and `Field` (SearchOrders)."""
    for name in names:
        for key in (name, f"@{name}", name.lstrip("@")):
            val = obj.get(key)
            if val not in (None, ""):
                return val
    return None


def _parse_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(str(value).strip()))
    except (ValueError, TypeError):
        return None


def _parse_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value).strip())
    except (ValueError, TypeError):
        return None


def _parse_city_state_from_address(address: str | None) -> tuple[str | None, str | None]:
    if not address:
        return None, None
    match = _ADDR_CITY_STATE_RE.search(str(address))
    if not match:
        return None, None
    return match.group(1).strip() or None, match.group(2).strip().upper() or None


def _extract_tz(text: str | None) -> str | None:
    if not text:
        return None
    match = _TZ_SUFFIX_RE.search(str(text))
    return match.group(1).upper() if match else None


def _strip_tz(text: str | None) -> str | None:
    if not text:
        return None
    return _TZ_SUFFIX_RE.sub("", str(text)).strip()


_ECOURIER_DT_FORMATS = (
    "%m/%d/%Y %I:%M:%S %p",
    "%m/%d/%Y %I:%M %p",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M",
    "%m/%d/%Y",
)


def _parse_ecourier_datetime(raw: Any) -> str | None:
    if raw in (None, ""):
        return None
    cleaned = _strip_tz(str(raw))
    if not cleaned:
        return None
    for fmt in _ECOURIER_DT_FORMATS:
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
    return parse_loose_datetime(cleaned)


def _unwrap_payload(raw: Any) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Return (search_order, detail_order, root_dict) from combined or single e-Courier payloads."""
    if not isinstance(raw, dict):
        return {}, {}, {}

    search_order: dict[str, Any] = {}
    detail_order: dict[str, Any] = {}

    if "search" in raw or "order" in raw:
        if isinstance(raw.get("search"), dict):
            search_order = raw["search"]
        order_blob = raw.get("order")
        if isinstance(order_blob, dict):
            if isinstance(order_blob.get("Order"), dict):
                detail_order = order_blob["Order"]
            else:
                detail_order = order_blob
        return search_order, detail_order, raw

    if isinstance(raw.get("Order"), dict):
        return {}, raw["Order"], raw

    if isinstance(raw.get("Orders"), list) and raw["Orders"] and isinstance(raw["Orders"][0], dict):
        return raw["Orders"][0], {}, raw

    if any(k in raw for k in ("@OrderID", "@OrderNumber", "@OrderStatus")):
        return {}, raw, raw

    if any(k in raw for k in ("OrderID", "OrderNumber", "LatestActivity")):
        return raw, {}, raw

    return {}, {}, raw


def _extract_stops(search_order: dict[str, Any], detail_order: dict[str, Any]) -> list[dict[str, Any]]:
    stops_container = detail_order.get("Stops")
    if isinstance(stops_container, dict):
        detail_stops = [s for s in _as_list(stops_container.get("Stop")) if isinstance(s, dict)]
        if detail_stops:
            return detail_stops
    elif isinstance(stops_container, list):
        detail_stops = [s for s in stops_container if isinstance(s, dict)]
        if detail_stops:
            return detail_stops

    search_stops = search_order.get("Stops")
    if isinstance(search_stops, list):
        return [s for s in search_stops if isinstance(s, dict)]
    return []


def _stop_location_info(stop: dict[str, Any]) -> dict[str, Any]:
    city = _attr(stop, "City")
    state = _attr(stop, "State")
    address = _attr(stop, "StopAddress", "Address")
    if not (city and state):
        parsed_city, parsed_state = _parse_city_state_from_address(str(address) if address else None)
        city = city or parsed_city
        state = state or parsed_state
    location = compose_city_state(city, state) or first_non_empty(_attr(stop, "StopName", "Name"), address)
    tz = _attr(stop, "ScheduledDateTimeTZ", "TimeZone", "TZ")
    return {
        "name": _attr(stop, "StopName", "Name"),
        "address": address,
        "city": str(city).strip() if city not in (None, "") else None,
        "state": str(state).strip().upper() if state not in (None, "") else None,
        "location": str(location) if location not in (None, "") else None,
        "lat": _parse_float(_attr(stop, "Latitude", "Lat")),
        "long": _parse_float(_attr(stop, "Longitude", "Lng", "Long")),
        "tz": str(tz).strip().upper() if tz not in (None, "") else None,
        "stop_type": str(_attr(stop, "StopType") or "").strip().upper(),
        "sequence": str(_attr(stop, "Sequence") or "").strip(),
    }


def _find_stop(stops: list[dict[str, Any]], stop_type: str) -> dict[str, Any] | None:
    matches = [s for s in stops if str(_attr(s, "StopType") or "").strip().upper() == stop_type]
    if not matches:
        return None
    return matches[0] if stop_type == "P" else matches[-1]


def _parse_events(
    search_order: dict[str, Any],
    detail_order: dict[str, Any],
    stops: list[dict[str, Any]],
) -> list[TrackingEvent]:
    stops_by_seq: dict[str, dict[str, Any]] = {}
    default_tz: str | None = None
    for idx, stop in enumerate(stops, start=1):
        info = _stop_location_info(stop)
        seq = info["sequence"] or str(idx)
        stops_by_seq[seq] = info
        if not default_tz and info["tz"]:
            default_tz = info["tz"]

    if not default_tz:
        default_tz = _extract_tz(search_order.get("LatestActivity"))

    delivery_stop = _find_stop(stops, "D") or (stops[-1] if stops else None)
    pickup_stop = _find_stop(stops, "P") or (stops[0] if stops else None)
    delivery_info = _stop_location_info(delivery_stop) if delivery_stop else {}
    pickup_info = _stop_location_info(pickup_stop) if pickup_stop else {}

    events: list[TrackingEvent] = []
    order_events_container = detail_order.get("OrderEvents")
    raw_events: list[dict[str, Any]] = []
    if isinstance(order_events_container, dict):
        raw_events = [
            e for e in _as_list(order_events_container.get("OrderEvent")) if isinstance(e, dict)
        ]
    elif isinstance(order_events_container, list):
        raw_events = [e for e in order_events_container if isinstance(e, dict)]

    for item in raw_events:
        event_type = str(_attr(item, "EventType", "EventCode", "Code") or "").strip()
        note = str(_attr(item, "Note", "Description") or "").strip()
        raw_dt = _attr(item, "EventDateTime", "DateTime", "OccurredDateTime")
        timestamp = _parse_ecourier_datetime(raw_dt)
        tz = _extract_tz(str(raw_dt) if raw_dt else None) or default_tz

        # Match event to a stop when Note mentions "Stop: N" or pickup/delivery.
        stop_info: dict[str, Any] = {}
        stop_match = re.search(r"Stop:\s*(\d+)", note, re.IGNORECASE)
        if stop_match and stop_match.group(1) in stops_by_seq:
            stop_info = stops_by_seq[stop_match.group(1)]
        elif "delivery" in event_type.lower() or "delivery" in note.lower():
            stop_info = delivery_info
        elif "pickup" in event_type.lower() or "pickup" in note.lower():
            stop_info = pickup_info

        description = event_type
        if note and note.lower() != event_type.lower():
            description = f"{event_type} - {note}" if event_type else note

        events.append(
            TrackingEvent(
                timestamp=timestamp,
                description=description or None,
                location=stop_info.get("location"),
                status=event_type or description or None,
                code=event_type or "EVENT",
                timezone=stop_info.get("tz") or tz,
                city=stop_info.get("city"),
                state=stop_info.get("state"),
                lat=stop_info.get("lat"),
                long=stop_info.get("long"),
            )
        )

    # Supplement milestone events (Picked Up / Delivered / Dispatched) when not already represented.
    delivered_ts = _parse_ecourier_datetime(
        first_non_empty(
            _attr(detail_order, "DeliveredDateTime", "PodDateTime"),
            search_order.get("LatestDT")
            if "delivered" in str(search_order.get("LatestActivity") or "").lower()
            else None,
        )
    )
    picked_up_ts = _parse_ecourier_datetime(_attr(detail_order, "PickedUpDateTime"))
    dispatched_ts = _parse_ecourier_datetime(
        first_non_empty(_attr(detail_order, "DispatchDateTime"), search_order.get("Dispatched"))
    )

    existing_codes = {(ev.code or "").strip().upper() for ev in events}
    if delivered_ts and "DELIVERED" not in existing_codes:
        pod_name = _attr(detail_order, "PodName")
        desc = f"Delivered (Signed by {pod_name})" if pod_name else "Delivered"
        events.insert(
            0,
            TrackingEvent(
                timestamp=delivered_ts,
                description=desc,
                location=delivery_info.get("location"),
                status="Delivered",
                code="DELIVERED",
                timezone=delivery_info.get("tz") or default_tz,
                city=delivery_info.get("city"),
                state=delivery_info.get("state"),
                lat=delivery_info.get("lat"),
                long=delivery_info.get("long"),
            ),
        )
    if picked_up_ts and "PICKED_UP" not in existing_codes:
        events.append(
            TrackingEvent(
                timestamp=picked_up_ts,
                description="Picked Up",
                location=pickup_info.get("location"),
                status="Picked Up",
                code="PICKED_UP",
                timezone=pickup_info.get("tz") or default_tz,
                city=pickup_info.get("city"),
                state=pickup_info.get("state"),
                lat=pickup_info.get("lat"),
                long=pickup_info.get("long"),
            )
        )
    if not events and dispatched_ts:
        events.append(
            TrackingEvent(
                timestamp=dispatched_ts,
                description="Dispatched",
                location=pickup_info.get("location"),
                status="Dispatched",
                code="DISPATCHED",
                timezone=pickup_info.get("tz") or default_tz,
                city=pickup_info.get("city"),
                state=pickup_info.get("state"),
                lat=pickup_info.get("lat"),
                long=pickup_info.get("long"),
            )
        )

    return events


def parse_fifth_dimension_response(raw: Any, job: TrackingJob) -> TrackingResult:
    """Parse e-Courier SearchOrders + GetJsonOrder JSON into canonical TrackingResult."""
    search_order, detail_order, root = _unwrap_payload(raw)
    stops = _extract_stops(search_order, detail_order)

    pickup_stop = _find_stop(stops, "P") or (stops[0] if stops else None)
    delivery_stop = _find_stop(stops, "D") or (stops[-1] if len(stops) > 1 else None)
    pickup_info = _stop_location_info(pickup_stop) if pickup_stop else {}
    delivery_info = _stop_location_info(delivery_stop) if delivery_stop else {}

    reference = str(
        first_non_empty(
            _attr(detail_order, "OrderNumber", "OrderID"),
            search_order.get("OrderNumber"),
            search_order.get("OrderID"),
            _attr(detail_order, "Auth"),
            search_order.get("OrderAuth"),
            job.search_value,
        )
        or job.search_value
    )

    latest_activity = str(search_order.get("LatestActivity") or "").strip()
    delivered_raw = first_non_empty(
        _attr(detail_order, "DeliveredDateTime"),
        _attr(detail_order, "PodDateTime"),
        _attr(delivery_stop, "PodDateTime", "DepartDateTime", "ArriveDateTime") if delivery_stop else None,
    )
    if not delivered_raw and latest_activity:
        m = _DELIVERED_PREFIX_RE.search(latest_activity)
        if m:
            delivered_raw = m.group(1).strip()

    pod_datetime = _parse_ecourier_datetime(delivered_raw)
    pod_name = first_non_empty(
        _attr(detail_order, "PodName"),
        _attr(delivery_stop, "PodName") if delivery_stop else None,
    )
    pickup_date = _parse_ecourier_datetime(
        first_non_empty(
            _attr(detail_order, "PickedUpDateTime"),
            _attr(pickup_stop, "DepartDateTime", "ArriveDateTime", "ScheduledDateTime")
            if pickup_stop
            else None,
        )
    )
    eta = _parse_ecourier_datetime(
        first_non_empty(
            search_order.get("ETA"),
            search_order.get("DueBy"),
            _attr(delivery_stop, "ScheduledDateTime") if delivery_stop else None,
        )
    )

    events = _parse_events(search_order, detail_order, stops)

    # Determine canonical status from most specific signal available.
    status = "UNKNOWN"
    if latest_activity:
        status = status_from_text(latest_activity, FIFTH_DIMENSION_CONFIG.status_map)
    if status == "UNKNOWN" and pod_datetime:
        status = "DELIVERED"
    if status == "UNKNOWN" and events:
        for ev in (events[0], events[-1]):
            candidate = status_from_text(
                ev.status or ev.description,
                FIFTH_DIMENSION_CONFIG.status_map,
            )
            if candidate != "UNKNOWN":
                status = candidate
                break
    if status == "UNKNOWN" and pickup_date:
        status = "PICKED_UP"
    if status == "UNKNOWN":
        order_status = str(_attr(detail_order, "OrderStatus") or "").strip().upper()
        if order_status in ("I", "P"):
            status = "DELIVERED"
        elif order_status == "N":
            status = "LABEL_CREATED"
        elif _attr(detail_order, "DispatchDateTime") or search_order.get("Dispatched"):
            status = "IN_TRANSIT"

    origin = first_non_empty(pickup_info.get("location"), pickup_info.get("name"), pickup_info.get("address"))
    destination = first_non_empty(
        delivery_info.get("location"), delivery_info.get("name"), delivery_info.get("address")
    )
    pieces = _parse_int(_attr(detail_order, "Pieces"))
    weight = _parse_float(_attr(detail_order, "Weight"))
    service_level = first_non_empty(_attr(detail_order, "Service"))

    raw_status = first_non_empty(
        latest_activity or None,
        _attr(detail_order, "OrderStatus"),
    )

    return TrackingResult(
        reference=reference,
        ref_type="PRO",
        carrier_code=FIFTH_DIMENSION_CONFIG.code,
        bill_to=str(resolve_job_bill_to(job)),
        status=status,
        raw_status=str(raw_status) if raw_status not in (None, "") else None,
        delivered=status == "DELIVERED",
        pickup_date=pickup_date,
        delivery_date=pod_datetime,
        eta=eta,
        origin=str(origin) if origin not in (None, "") else None,
        destination=str(destination) if destination not in (None, "") else None,
        pieces=pieces,
        weight=weight,
        service_level=str(service_level) if service_level not in (None, "") else None,
        pod_name=str(pod_name).strip() if pod_name not in (None, "") else None,
        pod_datetime=pod_datetime,
        events=events,
        raw=root,
    )


def build_fifth_dimension_activity(
    job: TrackingJob,
    result: TrackingResult | None,
    ctx: ActivityContext,
) -> CarrierActivityPayload:
    """Build the TMS AddCarrierActivity payload for 5th Dimension Logistix."""
    return build_activity_payload(
        job,
        result,
        ctx,
        include_city_state=True,
    )
