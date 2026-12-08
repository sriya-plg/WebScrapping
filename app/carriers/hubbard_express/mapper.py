"""Pure Python Hubbard Express (e-Courier) JSON -> TrackingResult -> CarrierActivityPayload.

Supports all verified live e-Courier response shapes:
  1. ``GetJsonOrder`` detail payload (XML-to-JSON ``@``-prefixed attributes under ``Order``)
  2. ``SearchOrders`` summary payload (``Total``, ``Orders[]``)
  3. Combined bundle (``{"search": <SearchOrders>, "detail": <GetJsonOrder>}``)
  4. ``GuestSearchOrders`` payload (``Status``, ``Total``, ``Results[]``)
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from app.carriers.hubbard_express.config import (
    ECOURIER_SINGLE_LETTER_STATUS_MAP,
    HUBBARD_CARRIER_CODE,
    HUBBARD_CARRIER_ID,
    HUBBARD_CARRIER_NAME,
    HUBBARD_EXPRESS_CONFIG,
)
from app.carriers.shared.parsing import (
    apply_us_zone_abbrev,
    first_non_empty,
    parse_loose_datetime,
    status_from_text,
)
from app.models import TrackingEvent, TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload, build_activity_payload

_STOP_ADDR_RX = re.compile(
    r"^(?P<address>[^,]+),\s*(?P<city>[^,]+),\s*(?P<state>[A-Z]{2}),\s*(?P<zip>[A-Za-z0-9 -]+?)(?:,\s*(?P<country>[A-Za-z ]+))?$"
)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_item_list(value: Any) -> list[dict[str, Any]]:
    """Normalize XML-to-JSON single dict or list of dicts into a list of dicts."""
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        return [value]
    return []


def _attr(obj: Any, *names: str) -> Any:
    """Return the first non-empty value for ``name`` or ``@name`` in ``obj``."""
    if not isinstance(obj, dict):
        return None
    for name in names:
        for key in (name, f"@{name}"):
            val = obj.get(key)
            if val not in (None, "", []):
                return val
    return None


def _time_sort_key(ts: str | None) -> tuple[int, float | str]:
    if ts:
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return (1, dt.timestamp())
        except ValueError:
            pass
    return (0, ts or "")


def _parse_ts(raw_val: Any, tz_label: str | None = None) -> str | None:
    if raw_val in (None, ""):
        return None
    text = re.sub(r"\s+", " ", str(raw_val).strip())
    parsed: str | None = None
    for fmt in (
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M:%S%p",
        "%Y-%m-%d %I:%M:%S %p",
    ):
        try:
            parsed = datetime.strptime(text, fmt).isoformat()
            break
        except ValueError:
            continue
    if parsed is None:
        parsed = parse_loose_datetime(raw_val)
    if parsed and tz_label:
        return apply_us_zone_abbrev(parsed, tz_label) or parsed
    return parsed


def _normalize_hubbard_status(raw_status: Any) -> str:
    if raw_status is None:
        return "UNKNOWN"
    cleaned = str(raw_status).strip()
    if not cleaned:
        return "UNKNOWN"
    if len(cleaned) == 1 and cleaned.upper() in ECOURIER_SINGLE_LETTER_STATUS_MAP:
        return ECOURIER_SINGLE_LETTER_STATUS_MAP[cleaned.upper()]
    return status_from_text(cleaned, HUBBARD_EXPRESS_CONFIG.status_map)


def _select_best_order_from_list(candidates: list[dict[str, Any]], search_value: str) -> dict[str, Any]:
    """Choose the best matching order from a list (e.g. multi-leg HAWB search results).

    Prefers exact ``OrderNumber``/``OrderID`` match; when multiple legs share the same
    ``OrderAuth`` (HAWB), picks the leg with the latest ``LatestDT`` (final delivery leg).
    """
    if not candidates:
        return {}
    target = str(search_value or "").strip().casefold()
    if target:
        exact_order = [
            item
            for item in candidates
            if str(_attr(item, "OrderNumber", "OrderID") or "").strip().casefold() == target
        ]
        if exact_order:
            candidates = exact_order
        else:
            auth_matches = [
                item
                for item in candidates
                if str(_attr(item, "OrderAuth", "Auth", "OrderAlias") or "").strip().casefold() == target
            ]
            if auth_matches:
                candidates = auth_matches

    if len(candidates) == 1:
        return candidates[0]

    def _recency(item: dict[str, Any]) -> tuple[int, float | str]:
        raw_dt = _attr(item, "LatestDT", "DeliveredDateTime", "PodDateTime", "Dispatched")
        return _time_sort_key(parse_loose_datetime(raw_dt) if raw_dt else None)

    return max(candidates, key=_recency)


def _extract_order_record(raw: Any, search_value: str = "") -> tuple[dict[str, Any], dict[str, Any]]:
    """Return ``(primary_record, summary_record)`` from any e-Courier response shape."""
    if isinstance(raw, list):
        chosen = _select_best_order_from_list([x for x in raw if isinstance(x, dict)], search_value)
        return chosen, chosen

    if not isinstance(raw, dict):
        return {}, {}

    # Combined bundle: {"search": <SearchOrders>, "detail": <GetJsonOrder>}
    if "detail" in raw or "search" in raw:
        search_part = raw.get("search")
        detail_part = raw.get("detail")
        summary_rec, _ = _extract_order_record(search_part, search_value) if search_part else ({}, {})
        detail_rec, _ = _extract_order_record(detail_part, search_value) if detail_part else ({}, {})
        return (detail_rec or summary_rec), summary_rec

    # GetJsonOrder: {"Order": {"@OrderID": ..., ...}}
    if isinstance(raw.get("Order"), dict):
        return raw["Order"], {}

    # SearchOrders: {"Total": "3", "Orders": [...]}
    if isinstance(raw.get("Orders"), list):
        chosen = _select_best_order_from_list(
            [x for x in raw["Orders"] if isinstance(x, dict)],
            search_value,
        )
        return chosen, chosen

    # GuestSearchOrders: {"Status": "0", "Total": 1, "Results": [...]}
    if isinstance(raw.get("Results"), list):
        chosen = _select_best_order_from_list(
            [x for x in raw["Results"] if isinstance(x, dict)],
            search_value,
        )
        return chosen, chosen

    if any(
        key in raw
        for key in (
            "OrderNumber",
            "@OrderNumber",
            "OrderID",
            "@OrderID",
            "Stops",
            "OrderStatus",
            "@OrderStatus",
            "OrderEvents",
            "Events",
        )
    ):
        return raw, {}

    return {}, {}


def _extract_stops(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract stop dicts from either ``Stops: [...]`` or ``Stops: {"Stop": [...]}``."""
    raw_stops = record.get("Stops")
    if isinstance(raw_stops, list):
        return [s for s in raw_stops if isinstance(s, dict)]
    if isinstance(raw_stops, dict):
        return _as_item_list(raw_stops.get("Stop"))
    return []


def _extract_job_stops(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract ``Jobs.Job[].JobStops.JobStop[]`` from a ``GetJsonOrder`` payload."""
    raw_jobs = record.get("Jobs")
    if isinstance(raw_jobs, dict):
        jobs = _as_item_list(raw_jobs.get("Job"))
    elif isinstance(raw_jobs, list):
        jobs = [j for j in raw_jobs if isinstance(j, dict)]
    else:
        jobs = []

    job_stops: list[dict[str, Any]] = []
    for job in jobs:
        js_container = job.get("JobStops")
        if isinstance(js_container, dict):
            job_stops.extend(_as_item_list(js_container.get("JobStop")))
        elif isinstance(js_container, list):
            job_stops.extend(s for s in js_container if isinstance(s, dict))
    return job_stops


def _parse_stop_address(stop: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized address components from an e-Courier Stop or JobStop."""
    city = _attr(stop, "City")
    state = _attr(stop, "State")
    zip_code = _attr(stop, "Zip", "ZipCode")
    address = _attr(stop, "Address")
    country = _attr(stop, "Country")

    combined = _attr(stop, "StopAddress")
    if combined and not (city and state):
        m = _STOP_ADDR_RX.match(str(combined).strip())
        if m:
            address = address or m.group("address").strip()
            city = city or m.group("city").strip()
            state = state or m.group("state").strip()
            zip_code = zip_code or m.group("zip").strip()
            country = country or (m.group("country").strip() if m.group("country") else None)
        elif not address:
            address = str(combined).strip()

    fields = {
        "name": _attr(stop, "Name", "StopName"),
        "address": address,
        "city": city,
        "state": state,
        "zip": zip_code,
        "country": country,
        "lat": _attr(stop, "Latitude", "Lat"),
        "long": _attr(stop, "Longitude", "Lng", "Long"),
    }
    return {k: v for k, v in fields.items() if v not in (None, "")}


def _format_location(stop: dict[str, Any]) -> str | None:
    parsed = _parse_stop_address(stop)
    city = str(parsed.get("city") or "").strip()
    state = str(parsed.get("state") or "").strip()
    zip_code = str(parsed.get("zip") or "").strip()
    if city and state:
        return f"{city}, {state}" + (f" {zip_code}" if zip_code else "")
    if city:
        return city
    addr = str(parsed.get("address") or "").strip()
    return addr or None


def _find_pickup_and_delivery_stops(stops: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    if not stops:
        return {}, {}
    pickup: dict[str, Any] = {}
    delivery: dict[str, Any] = {}
    for stop in stops:
        stype = str(_attr(stop, "StopType", "Type") or "").strip().upper()
        if stype in ("P", "PICKUP", "ORIGIN") and not pickup:
            pickup = stop
        elif stype in ("D", "DELIVERY", "DESTINATION", "B"):
            delivery = stop
    if not pickup and stops:
        pickup = stops[0]
    if not delivery and len(stops) >= 2:
        delivery = stops[-1]
    return pickup, delivery


def _detect_timezone(stops: list[dict[str, Any]]) -> str | None:
    for stop in stops:
        tz = _attr(stop, "ScheduledDateTimeTZ", "TimeZone")
        if tz:
            return str(tz).strip()
    return None


def _extract_documents(record: dict[str, Any]) -> list[dict[str, Any]]:
    raw_files = record.get("OrderFiles")
    if isinstance(raw_files, dict):
        files = _as_item_list(raw_files.get("OrderFile"))
    elif isinstance(raw_files, list):
        files = [f for f in raw_files if isinstance(f, dict)]
    else:
        files = []

    docs: list[dict[str, Any]] = []
    for f in files:
        doc = {
            "id": _attr(f, "OrderFileID"),
            "description": _attr(f, "Description"),
            "file_name": _attr(f, "FileName"),
            "content_type": _attr(f, "ContentType"),
        }
        cleaned = {k: v for k, v in doc.items() if v not in (None, "")}
        if cleaned:
            docs.append(cleaned)
    return docs


def _extract_events(
    record: dict[str, Any],
    *,
    stops: list[dict[str, Any]],
    job_stops: list[dict[str, Any]],
    tz_label: str | None,
) -> list[TrackingEvent]:
    events: list[TrackingEvent] = []

    # 1. Explicit OrderEvents / Events arrays (if present)
    raw_events = _as_item_list(record.get("OrderEvents")) or _as_item_list(record.get("Events"))
    for ev in raw_events:
        ts_raw = _attr(ev, "EventDateTime", "DateTime", "Timestamp", "CreatedDateTime")
        ts = _parse_ts(ts_raw, tz_label)
        ev_type = _attr(ev, "EventType", "Code", "Status")
        desc = _attr(ev, "Note", "Description", "EventDescription") or ev_type
        if not any((ts, ev_type, desc)):
            continue
        events.append(
            TrackingEvent(
                timestamp=ts,
                code=str(ev_type)[:50] if ev_type else "EVENT",
                status=str(ev_type) if ev_type else None,
                description=str(desc) if desc else None,
                city=_attr(ev, "City"),
                state=_attr(ev, "State"),
                location=_attr(ev, "Location"),
                lat=_attr(ev, "Latitude", "Lat"),
                long=_attr(ev, "Longitude", "Lng"),
            )
        )

    # 2. Order-level milestones from GetJsonOrder / SearchOrders
    pickup_stop, delivery_stop = _find_pickup_and_delivery_stops(job_stops or stops)
    pickup_addr = _parse_stop_address(pickup_stop)
    order_milestones = (
        ("CreateDate", "CREATED", "Order created"),
        ("DispatchDateTime", "DISPATCHED", "Order dispatched"),
        ("Dispatched", "DISPATCHED", "Order dispatched"),
    )
    for field_name, code, desc in order_milestones:
        raw_dt = _attr(record, field_name)
        if raw_dt:
            events.append(
                TrackingEvent(
                    timestamp=_parse_ts(raw_dt, tz_label),
                    code=code,
                    status=code,
                    description=desc,
                    city=pickup_addr.get("city"),
                    state=pickup_addr.get("state"),
                    location=_format_location(pickup_stop) if pickup_stop else None,
                    lat=pickup_addr.get("lat"),
                    long=pickup_addr.get("long"),
                )
            )

    # 3. Stop / JobStop execution milestones (actual ArriveDateTime, DepartDateTime, PodDateTime)
    milestone_stops = job_stops if job_stops else stops
    for stop in milestone_stops:
        stype = str(_attr(stop, "StopType", "Type") or "").strip().upper()
        is_pickup = stype in ("P", "PICKUP", "ORIGIN")
        is_delivery = stype in ("D", "DELIVERY", "DESTINATION", "B")
        stop_label = "Pickup" if is_pickup else "Delivery" if is_delivery else "Stop"
        addr = _parse_stop_address(stop)
        loc = _format_location(stop)
        stop_name = addr.get("name") or stop_label

        arrive_dt = _attr(stop, "ArriveDateTime")
        if arrive_dt:
            events.append(
                TrackingEvent(
                    timestamp=_parse_ts(arrive_dt, tz_label),
                    code=f"{stop_label.upper()}_ARRIVED",
                    status=f"{stop_label.upper()}_ARRIVED",
                    description=f"Arrived at {stop_label.lower()} ({stop_name})",
                    city=addr.get("city"),
                    state=addr.get("state"),
                    location=loc,
                    lat=addr.get("lat"),
                    long=addr.get("long"),
                )
            )

        depart_dt = _attr(stop, "DepartDateTime")
        if depart_dt:
            code = "PICKED_UP" if is_pickup else f"{stop_label.upper()}_DEPARTED"
            desc = (
                f"Picked up from {stop_name}"
                if is_pickup
                else f"Departed {stop_label.lower()} ({stop_name})"
            )
            events.append(
                TrackingEvent(
                    timestamp=_parse_ts(depart_dt, tz_label),
                    code=code,
                    status=code,
                    description=desc,
                    city=addr.get("city"),
                    state=addr.get("state"),
                    location=loc,
                    lat=addr.get("lat"),
                    long=addr.get("long"),
                )
            )

        pod_dt = _attr(stop, "PodDateTime")
        if pod_dt and is_delivery:
            pod_signer = _attr(stop, "PodName")
            desc = (
                f"Delivered to {stop_name} - signed by {pod_signer}"
                if pod_signer
                else f"Delivered to {stop_name}"
            )
            events.append(
                TrackingEvent(
                    timestamp=_parse_ts(pod_dt, tz_label),
                    code="DELIVERED",
                    status="DELIVERED",
                    description=desc,
                    city=addr.get("city"),
                    state=addr.get("state"),
                    location=loc,
                    lat=addr.get("lat"),
                    long=addr.get("long"),
                )
            )

    # 4. Fallback: SearchOrders LatestActivity when no granular stop timestamps exist
    if not events:
        latest_act = _attr(record, "LatestActivity")
        latest_dt = _attr(record, "LatestDT")
        if latest_act or latest_dt:
            deliv_addr = _parse_stop_address(delivery_stop)
            events.append(
                TrackingEvent(
                    timestamp=_parse_ts(latest_dt, tz_label),
                    code="LATEST_ACTIVITY",
                    status=str(latest_act) if latest_act else None,
                    description=str(latest_act) if latest_act else None,
                    city=deliv_addr.get("city"),
                    state=deliv_addr.get("state"),
                    location=_format_location(delivery_stop) if delivery_stop else None,
                    lat=deliv_addr.get("lat"),
                    long=deliv_addr.get("long"),
                )
            )

    # Deduplicate and sort chronologically
    seen: set[tuple[Any, ...]] = set()
    unique: list[TrackingEvent] = []
    for ev in events:
        key = (ev.code, ev.description, ev.timestamp, ev.city, ev.state)
        if key not in seen:
            seen.add(key)
            unique.append(ev)
    unique.sort(key=lambda e: _time_sort_key(e.timestamp))
    return unique


def parse_hubbard_response(raw: Any, job: TrackingJob) -> TrackingResult:
    """Parse a Hubbard Express e-Courier JSON payload into canonical ``TrackingResult``."""
    root = raw if isinstance(raw, dict) else {"Results": raw} if isinstance(raw, list) else {}
    record, summary_record = _extract_order_record(root, job.search_value)

    stops = _extract_stops(record) or _extract_stops(summary_record)
    job_stops = _extract_job_stops(record)
    tz_label = _detect_timezone(stops) or _detect_timezone(job_stops)

    pickup_stop, delivery_stop = _find_pickup_and_delivery_stops(job_stops or stops)

    order_number = _attr(record, "OrderNumber", "OrderID") or _attr(summary_record, "OrderNumber", "OrderID")
    order_auth = _attr(record, "Auth", "OrderAuth") or _attr(summary_record, "OrderAuth", "Auth")
    search_cf = str(job.search_value or "").strip().casefold()
    if order_auth and str(order_auth).strip().casefold() == search_cf:
        reference = str(order_auth)
        ref_type = "HAWB"
    elif order_number and str(order_number).strip().casefold() == search_cf:
        reference = str(order_number)
        ref_type = "ORDER"
    else:
        reference = str(first_non_empty(order_number, order_auth, job.search_value) or job.search_value)
        ref_type = "HAWB" if (order_auth and reference == str(order_auth)) else "ORDER"

    origin = first_non_empty(
        _format_location(pickup_stop),
        _attr(record, "PickUpAddress", "Origin"),
    )
    destination = first_non_empty(
        _format_location(delivery_stop),
        _attr(record, "DesAddress", "Destination"),
    )

    pickup_date_raw = first_non_empty(
        _attr(record, "PickedUpDateTime", "PickupDateTime"),
        _attr(pickup_stop, "DepartDateTime", "ArriveDateTime"),
    )
    pickup_date = _parse_ts(pickup_date_raw, tz_label)

    pod_name = first_non_empty(
        _attr(record, "PodName", "SignedBy"),
        _attr(delivery_stop, "PodName"),
    )
    pod_dt_raw = first_non_empty(
        _attr(record, "PodDateTime", "DeliveredDateTime"),
        _attr(delivery_stop, "PodDateTime"),
    )
    pod_datetime = _parse_ts(pod_dt_raw, tz_label)

    delivery_date_raw = first_non_empty(
        pod_dt_raw,
        _attr(delivery_stop, "DepartDateTime"),
    )
    delivery_date = _parse_ts(delivery_date_raw, tz_label)

    eta_raw = first_non_empty(
        _attr(record, "ETA", "DeliveryBy", "DueDateTime", "ScheduledDateTime"),
        _attr(summary_record, "ETA", "DueBy"),
        _attr(delivery_stop, "ScheduledDateTime"),
    )
    eta = _parse_ts(eta_raw, tz_label)

    raw_status = first_non_empty(
        _attr(record, "OrderStatusFilter", "OrderStatusDescription", "OrderStatus"),
        _attr(summary_record, "LatestActivity"),
        _attr(record, "LatestActivity", "StatusDescription", "Status"),
    )

    events = _extract_events(record, stops=stops, job_stops=job_stops, tz_label=tz_label)

    status = _normalize_hubbard_status(raw_status)
    if status == "UNKNOWN" and pod_datetime:
        status = "DELIVERED"
    elif status == "UNKNOWN" and events:
        for ev in reversed(events):
            candidate = _normalize_hubbard_status(
                " ".join(p for p in (ev.status, ev.description) if p)
            )
            if candidate != "UNKNOWN":
                status = candidate
                break

    delivered = status == "DELIVERED" or bool(pod_datetime)
    if delivered and status == "UNKNOWN":
        status = "DELIVERED"

    # Never fabricate delivery_date or pod_datetime if not actually delivered.
    if not delivered:
        delivery_date = None
        pod_datetime = None

    pieces = first_non_empty(_attr(record, "Pieces", "PiecesCount"))
    weight = first_non_empty(_attr(record, "Weight", "TotalWeight"))
    service_level = first_non_empty(_attr(record, "ServiceDesc", "Service", "ServiceLevel"))

    enriched_raw = dict(root)
    enriched_raw["_hubbard_extracted"] = {
        "carrier_id": HUBBARD_CARRIER_ID,
        "carrier_name": HUBBARD_CARRIER_NAME,
        "order_id": _attr(record, "OrderID") or _attr(summary_record, "OrderID"),
        "order_number": order_number,
        "order_auth": order_auth,
        "tracking_number": first_non_empty(order_number, order_auth, job.search_value),
        "origin_detail": _parse_stop_address(pickup_stop),
        "destination_detail": _parse_stop_address(delivery_stop),
        "documents": _extract_documents(record),
    }

    return TrackingResult(
        reference=reference,
        ref_type=ref_type,
        carrier_code=HUBBARD_CARRIER_CODE,
        bill_to=str(job.carrier.bill_to),
        status=status,
        raw_status=str(raw_status) if raw_status is not None else None,
        delivered=delivered,
        pickup_date=pickup_date,
        delivery_date=delivery_date,
        eta=eta,
        origin=str(origin) if origin else None,
        destination=str(destination) if destination else None,
        pieces=pieces,
        weight=weight,
        service_level=str(service_level) if service_level is not None else None,
        pod_name=str(pod_name) if pod_name is not None else None,
        pod_datetime=pod_datetime,
        events=events,
        raw=enriched_raw,
    )


def build_hubbard_activity(
    job: TrackingJob,
    result: TrackingResult | None,
    ctx: ActivityContext,
) -> CarrierActivityPayload:
    """Build validated TMS ``AddCarrierActivity`` payload for Hubbard Express."""
    return build_activity_payload(
        job,
        result,
        ctx,
        pod_datetime_source_only=True,
        include_city_state=True,
    )


def to_standardized_shipment_dict(result: TrackingResult) -> dict[str, Any]:
    """Export a ``TrackingResult`` into the standardized carrier JSON summary format."""
    meta = _as_dict(result.raw.get("_hubbard_extracted"))
    raw_clean = {k: v for k, v in result.raw.items() if k != "_hubbard_extracted"}
    origin_detail = _as_dict(meta.get("origin_detail"))
    if not origin_detail and result.origin:
        origin_detail = {"location": result.origin}
    dest_detail = _as_dict(meta.get("destination_detail"))
    if not dest_detail and result.destination:
        dest_detail = {"location": result.destination}

    return {
        "carrier_code": HUBBARD_CARRIER_CODE,
        "carrier_id": HUBBARD_CARRIER_ID,
        "carrier_name": HUBBARD_CARRIER_NAME,
        "order_number": str(meta.get("order_number") or result.reference),
        "tracking_number": str(meta.get("tracking_number") or result.reference),
        "shipment_status": result.status,
        "origin": origin_detail,
        "destination": dest_detail,
        "pickup_date": result.pickup_date,
        "delivery_date": result.delivery_date,
        "tracking_events": [
            {
                "timestamp": ev.timestamp,
                "code": ev.code,
                "status": ev.status,
                "description": ev.description,
                "location": ev.location,
                "city": ev.city,
                "state": ev.state,
                "lat": ev.lat,
                "long": ev.long,
            }
            for ev in result.events
        ],
        "raw_response": raw_clean,
    }
