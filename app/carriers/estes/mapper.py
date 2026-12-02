"""Pure Python Estes JSON -> TrackingResult -> CarrierActivityPayload mapping."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.carriers.estes.config import ESTES_CONFIG
from app.carriers.shared.parsing import (
    first_non_empty,
    get_path,
    iso_offset_label,
    parse_loose_datetime,
    status_from_text,
    strip_time_offset,
)
from app.models import TrackingEvent, TrackingJob, TrackingResult
from app.tms.payload import (
    ActivityContext,
    CarrierActivityPayload,
    build_activity_payload,
)


def _compose_estes_timestamp(date_val: Any, time_val: Any, *, preserve_offset: bool = True) -> str | None:
    if date_val in (None, "") or time_val in (None, ""):
        return None
    time_text = str(time_val).strip()
    if not preserve_offset:
        time_text = str(strip_time_offset(time_text))
    combined = f"{str(date_val).strip()}T{time_text}"
    return parse_loose_datetime(combined) or combined


def _time_sort_key(ts: str | None) -> tuple[int, float | str]:
    if ts:
        try:
            dt = datetime.fromisoformat(ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return (1, dt.timestamp())
        except ValueError:
            pass
    return (0, ts or "")


def _geo_lat_long(container: Any) -> tuple[Any, Any]:
    """Estes returns GeoJSON [longitude, latitude] in geoCoordinates."""
    coords = get_path(container, "geoCoordinates", strip_offset=False)
    if isinstance(coords, list) and len(coords) >= 2:
        return coords[1], coords[0]
    lat = get_path(container, "latitude|lat")
    lng = get_path(container, "longitude|lng|long")
    return lat, lng


def _parse_movement_history(record: dict[str, Any]) -> list[TrackingEvent]:
    movements = record.get("movementHistory")
    if not isinstance(movements, list):
        return []

    origin_lat, origin_lng = _geo_lat_long(record.get("originTerminal"))
    dest_lat, dest_lng = _geo_lat_long(record.get("destinationTerminal"))
    events: list[TrackingEvent] = []

    for movement in movements:
        if not isinstance(movement, dict):
            continue
        location = movement.get("location") or {}
        city = get_path(location, "address.city")
        state = get_path(location, "address.state")
        lat, lng = _geo_lat_long(location)

        movement_id = str(movement.get("id") or "")
        if lat in (None, "") and lng in (None, ""):
            if movement_id == "Pickup":
                lat, lng = origin_lat, origin_lng
            elif movement_id == "Delivery":
                lat, lng = dest_lat, dest_lng

        children = movement.get("statusHistory")
        child_rows = [c for c in children if isinstance(c, dict)] if isinstance(children, list) else []
        if not child_rows:
            continue

        latest_ts: str | None = None
        latest_tz: str | None = None
        latest_key: tuple[int, float | str] | None = None

        for child in child_rows:
            ts = _compose_estes_timestamp(
                child.get("referenceDate"),
                child.get("referenceTime"),
                preserve_offset=True,
            ) or parse_loose_datetime(first_non_empty(child.get("date"), child.get("referenceDate")))
            tz = first_non_empty(child.get("timezone"), child.get("tz"), iso_offset_label(ts))
            status_val = first_non_empty(
                child.get("conciseStatus"),
                child.get("expandedStatus"),
                child.get("status"),
            )
            code_val = first_non_empty(
                child.get("conciseStatus"),
                child.get("expandedStatus"),
                child.get("code"),
                child.get("status"),
            )
            desc_val = first_non_empty(
                child.get("expandedStatus"),
                child.get("statusDescription"),
                child.get("description"),
            )
            events.append(
                TrackingEvent(
                    timestamp=ts,
                    status=status_val,
                    code=code_val,
                    description=desc_val,
                    city=city,
                    state=state,
                    timezone=tz,
                    lat=lat,
                    long=lng,
                )
            )
            key = _time_sort_key(ts)
            if latest_key is None or key >= latest_key:
                latest_key = key
                latest_ts = ts
                latest_tz = tz

        # Append one synthetic parent movement event anchored to the latest child scan time.
        parent_code = first_non_empty(
            movement.get("transportEventTypeCode"),
            movement.get("id"),
            movement.get("code"),
            movement.get("status"),
        )
        parent_desc = first_non_empty(
            movement.get("description"),
            movement.get("transportEventTypeCode"),
        )
        parent_status = first_non_empty(
            movement.get("conciseStatus"),
            movement.get("expandedStatus"),
            movement.get("status"),
        )
        events.append(
            TrackingEvent(
                timestamp=latest_ts,
                status=parent_status,
                code=parent_code,
                description=parent_desc,
                city=city,
                state=state,
                timezone=latest_tz,
                lat=lat,
                long=lng,
            )
        )

    # Deduplicate exact duplicate scan rows while preserving order.
    unique: dict[tuple[Any, ...], TrackingEvent] = {}
    for event in events:
        identity = (
            event.code,
            event.state,
            event.city,
            event.description,
            event.timestamp,
            event.timezone,
            event.lat,
            event.long,
        )
        unique[identity] = event
    return list(unique.values())


def _parse_flat_history(raw: dict[str, Any]) -> list[TrackingEvent]:
    history = raw.get("history")
    if not isinstance(history, list):
        return []
    events: list[TrackingEvent] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        raw_ts = first_non_empty(item.get("date"), item.get("referenceDate"), item.get("timestamp"))
        ts = parse_loose_datetime(raw_ts) if raw_ts else None
        tz = first_non_empty(item.get("timezone"), item.get("tz"), iso_offset_label(ts))
        lat, lng = _geo_lat_long(item.get("location") if isinstance(item.get("location"), dict) else item)
        events.append(
            TrackingEvent(
                timestamp=ts,
                status=first_non_empty(item.get("conciseStatus"), item.get("expandedStatus"), item.get("status")),
                code=first_non_empty(item.get("conciseStatus"), item.get("expandedStatus"), item.get("code"), item.get("status")),
                description=first_non_empty(item.get("expandedStatus"), item.get("statusDescription"), item.get("description")),
                location=item.get("location") if isinstance(item.get("location"), str) else None,
                city=get_path(item, "location.address.city"),
                state=get_path(item, "location.address.state"),
                timezone=tz,
                lat=lat,
                long=lng,
            )
        )
    return events


def parse_estes_response(raw: Any, job: TrackingJob) -> TrackingResult:
    """Parse an Estes shipment-history JSON payload into canonical TrackingResult."""
    root = raw if isinstance(raw, dict) else {"data": raw} if isinstance(raw, list) else {}
    data_list = root.get("data")
    record = data_list[0] if isinstance(data_list, list) and data_list and isinstance(data_list[0], dict) else {}
    shipment = root.get("shipment") if isinstance(root.get("shipment"), dict) else {}

    reference = str(first_non_empty(record.get("pro"), job.search_value) or job.search_value)
    raw_status = first_non_empty(
        get_path(record, "status.expandedStatus"),
        get_path(record, "status.conciseStatus"),
        shipment.get("status"),
    )
    pickup_date = first_non_empty(record.get("pickupDate"), shipment.get("pickupDate"))
    delivery_date = first_non_empty(record.get("deliveryDate"), shipment.get("deliveryDate"))
    eta = first_non_empty(get_path(record, "estimatedDelivery.endDate"), shipment.get("eta"))
    origin = first_non_empty(get_path(record, "shipper.address.city"), shipment.get("origin"))
    destination = first_non_empty(get_path(record, "consignee.address.city"), shipment.get("destination"))
    pieces = first_non_empty(record.get("piecesCount"), shipment.get("pieces"))
    weight = first_non_empty(record.get("totalWeight"), shipment.get("weight"))
    service_level = first_non_empty(
        record.get("serviceLevel"),
        record.get("service"),
        shipment.get("serviceLevel"),
    )
    pod_name = first_non_empty(
        record.get("receivedBy"),
        get_path(record, "driverInfo.name"),
        record.get("podName"),
        record.get("signedBy"),
        get_path(record, "delivery.signedBy"),
    )

    # Explicit podDateTime wins (keeping any offset); otherwise compose only when both deliveryDate & deliveryTime exist.
    explicit_pod_dt = record.get("podDateTime")
    if explicit_pod_dt not in (None, ""):
        pod_datetime = parse_loose_datetime(explicit_pod_dt) or str(explicit_pod_dt)
    else:
        pod_datetime = _compose_estes_timestamp(
            record.get("deliveryDate"),
            record.get("deliveryTime"),
            preserve_offset=False,
        )

    events = _parse_movement_history(record) if record.get("movementHistory") else _parse_flat_history(root)

    status = status_from_text(str(raw_status) if raw_status else None, ESTES_CONFIG.status_map)
    if status == "UNKNOWN" and events:
        for ev in (events[0], events[-1]):
            candidate = status_from_text(
                " ".join(part for part in (ev.status, ev.description) if part),
                ESTES_CONFIG.status_map,
            )
            if candidate != "UNKNOWN":
                status = candidate
                break

    return TrackingResult(
        reference=reference,
        ref_type="PRO",
        carrier_code=ESTES_CONFIG.code,
        bill_to=str(job.carrier.bill_to),
        status=status,
        raw_status=str(raw_status) if raw_status else None,
        delivered=status == "DELIVERED",
        pickup_date=str(pickup_date) if pickup_date is not None else None,
        delivery_date=str(delivery_date) if delivery_date is not None else None,
        eta=str(eta) if eta is not None else None,
        origin=str(origin) if origin is not None else None,
        destination=str(destination) if destination is not None else None,
        pieces=pieces,
        weight=weight,
        service_level=str(service_level) if service_level is not None else None,
        pod_name=str(pod_name) if pod_name is not None else None,
        pod_datetime=pod_datetime,
        events=events,
        raw=root,
    )


def build_estes_activity(
    job: TrackingJob,
    result: TrackingResult | None,
    ctx: ActivityContext,
) -> CarrierActivityPayload:
    """Build validated AddCarrierActivity payload with Estes timestamp and POD semantics."""
    return build_activity_payload(
        job,
        result,
        ctx,
        preserve_event_offsets=True,
        pod_datetime_source_only=True,
        include_city_state=True,
    )
