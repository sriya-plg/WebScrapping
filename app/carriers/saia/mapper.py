"""Pure Python Saia JSON -> TrackingResult -> CarrierActivityPayload mapping."""
from __future__ import annotations

from typing import Any

from app.carriers.saia.config import SAIA_CONFIG
from app.carriers.shared.parsing import (
    first_non_empty,
    get_path,
    parse_loose_datetime,
    status_from_text,
)
from app.models import TrackingEvent, TrackingJob, TrackingResult
from app.tms.payload import (
    ActivityContext,
    CarrierActivityPayload,
    build_activity_payload,
)


def _compose_date_time(date_val: Any, time_val: Any) -> str | None:
    parts = [str(part).strip() for part in (date_val, time_val) if part not in (None, "")]
    if not parts:
        return None
    joined = " ".join(parts)
    return parse_loose_datetime(joined) or joined


def _compose_city_state(city: Any, state: Any) -> str | None:
    parts = [str(part).strip() for part in (city, state) if part not in (None, "")]
    return ", ".join(parts) if parts else None


def _parse_saia_events(record: dict[str, Any]) -> list[TrackingEvent]:
    history = first_non_empty(
        record.get("history"),
        record.get("trackingHistory"),
        record.get("statusHistory"),
        record.get("events"),
    )
    if not isinstance(history, list):
        return []

    events: list[TrackingEvent] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        composed_ts = _compose_date_time(item.get("date"), item.get("time"))
        raw_ts = composed_ts or first_non_empty(
            item.get("date"),
            item.get("eventDate"),
            item.get("eventDateTime"),
            item.get("datetime"),
            item.get("timestamp"),
        )
        timestamp = parse_loose_datetime(raw_ts) if raw_ts else None
        city = item.get("city")
        state = item.get("state")
        location = _compose_city_state(city, state) or first_non_empty(city, item.get("location"))

        events.append(
            TrackingEvent(
                timestamp=timestamp,
                description=first_non_empty(
                    item.get("activity"),
                    item.get("description"),
                    item.get("statusDescription"),
                ),
                location=str(location) if location is not None else None,
                status=first_non_empty(
                    item.get("activity"),
                    item.get("status"),
                    item.get("statusDescription"),
                ),
                code=first_non_empty(
                    item.get("activity"),
                    item.get("statusCode"),
                    item.get("code"),
                    item.get("status"),
                ),
                timezone=first_non_empty(item.get("timezone"), item.get("tz")),
                city=str(city) if city not in (None, "") else None,
                state=str(state) if state not in (None, "") else None,
                lat=first_non_empty(item.get("latitude"), item.get("lat")),
                long=first_non_empty(item.get("longitude"), item.get("lng"), item.get("long")),
            )
        )
    return events


def parse_saia_response(raw: Any, job: TrackingJob) -> TrackingResult:
    """Parse either Saia summary (`find-by-pro-number`) or full details (`find-full-details`)."""
    if isinstance(raw, list):
        record = raw[0] if raw and isinstance(raw[0], dict) else {}
        root: dict[str, Any] = {"data": raw}
    elif isinstance(raw, dict):
        record = raw
        root = raw
    else:
        record = {}
        root = {}

    reference = str(
        first_non_empty(
            record.get("proNumber"),
            get_path(record, "referenceNumbers.proNumber"),
            job.search_value,
        )
        or job.search_value
    )
    raw_status = first_non_empty(
        get_path(record, "shipmentInformation.status"),
        get_path(record, "shipment.status"),
    )
    pickup_date = first_non_empty(
        get_path(record, "shipmentInformation.pickupDate"),
        get_path(record, "shipment.pickupDate"),
    )
    delivery_date = first_non_empty(
        get_path(record, "deliveryInformation.deliveryDate"),
        get_path(record, "delivery.deliveredDate"),
    )
    delivery_time = first_non_empty(
        get_path(record, "deliveryInformation.deliveryTime.to"),
        get_path(record, "delivery.deliveredTime"),
    )
    pod_datetime = _compose_date_time(delivery_date, delivery_time) or parse_loose_datetime(
        first_non_empty(
            get_path(record, "deliveryInformation.deliveryDate"),
            get_path(record, "delivery.deliveredDate"),
            get_path(record, "delivery.podDateTime"),
        )
    )

    eta = first_non_empty(
        get_path(record, "deliveryInformation.expectedDeliveryDate"),
        get_path(record, "delivery.expectedDate"),
    )
    origin = first_non_empty(
        get_path(record, "shipper.name"),
        get_path(record, "shipper.companyName"),
        get_path(record, "shipper.city"),
        get_path(record, "shipper.address.city"),
    )
    destination = first_non_empty(
        get_path(record, "consignee.name"),
        get_path(record, "consignee.companyName"),
        get_path(record, "consignee.city"),
        get_path(record, "consignee.address.city"),
    )
    pieces = first_non_empty(
        get_path(record, "shipmentInformation.totalPieces"),
        get_path(record, "shipment.pieces"),
    )
    weight = first_non_empty(
        get_path(record, "shipmentInformation.totalWeight"),
        get_path(record, "shipment.weight"),
    )
    service_level = first_non_empty(
        get_path(record, "shipmentInformation.type"),
        get_path(record, "shipment.serviceLevel"),
        get_path(record, "shipment.service"),
    )
    pod_name = first_non_empty(
        get_path(record, "deliveryInformation.signature"),
        get_path(record, "delivery.signedBy"),
        get_path(record, "delivery.podName"),
        get_path(record, "delivery.signature"),
    )

    events = _parse_saia_events(record)

    status = status_from_text(str(raw_status) if raw_status else None, SAIA_CONFIG.status_map)
    if status == "UNKNOWN" and events:
        for ev in (events[0], events[-1]):
            candidate = status_from_text(
                " ".join(part for part in (ev.status, ev.description) if part),
                SAIA_CONFIG.status_map,
            )
            if candidate != "UNKNOWN":
                status = candidate
                break

    return TrackingResult(
        reference=reference,
        ref_type="PRO",
        carrier_code=SAIA_CONFIG.code,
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


def build_saia_activity(
    job: TrackingJob,
    result: TrackingResult | None,
    ctx: ActivityContext,
) -> CarrierActivityPayload:
    """Build validated AddCarrierActivity payload with Saia city/state events."""
    return build_activity_payload(
        job,
        result,
        ctx,
        include_city_state=True,
    )
