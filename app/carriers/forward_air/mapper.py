"""Pure Python Forward Air JSON -> TrackingResult -> CarrierActivityPayload mapping."""
from __future__ import annotations

from typing import Any

from app.carriers.forward_air.config import FORWARD_AIR_CONFIG
from app.carriers.shared.bill_to import resolve_job_bill_to
from app.carriers.shared.parsing import (
    first_non_empty,
    iso_offset_label,
    parse_loose_datetime,
    status_from_text,
)
from app.models import TrackingEvent, TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload, build_activity_payload


def _parse_forward_air_events(record: dict[str, Any]) -> list[TrackingEvent]:
    statuses = record.get("Statuses")
    if not isinstance(statuses, list):
        return []

    events: list[TrackingEvent] = []
    for item in statuses:
        if not isinstance(item, dict):
            continue
        raw_ts = item.get("RecordDate")
        timestamp = parse_loose_datetime(raw_ts) if raw_ts not in (None, "") else None
        tz = first_non_empty(
            item.get("TimeZoneCode"),
            item.get("Timezone"),
            item.get("tz"),
            iso_offset_label(timestamp),
        )
        airport = item.get("AirportCode")
        desc = item.get("StatusDescription")
        code = first_non_empty(item.get("statusCode"), item.get("StatusCode"), desc)
        events.append(
            TrackingEvent(
                timestamp=timestamp,
                status=str(desc) if desc is not None else None,
                description=str(desc) if desc is not None else None,
                code=str(code) if code is not None else None,
                location=str(airport) if airport not in (None, "") else None,
                airport_code=str(airport) if airport not in (None, "") else None,
                timezone=str(tz) if tz not in (None, "") else None,
                lat=first_non_empty(item.get("Latitude"), item.get("lat")),
                long=first_non_empty(item.get("Longitude"), item.get("lng"), item.get("long")),
            )
        )
    return events


def parse_forward_air_response(raw: Any, job: TrackingJob) -> TrackingResult:
    """Parse one Forward Air shipment object into canonical TrackingResult."""
    if isinstance(raw, dict) and isinstance(raw.get("results"), list) and raw["results"]:
        record = raw["results"][0] if isinstance(raw["results"][0], dict) else {}
        root = raw
    elif isinstance(raw, dict):
        record = raw
        root = raw
    else:
        record = {}
        root = {}

    reference = str(first_non_empty(record.get("AirbillNumber"), job.search_value) or job.search_value)
    raw_status = record.get("CurrentStatusDescription")
    pod_date_raw = record.get("PodDate")
    pod_datetime = parse_loose_datetime(pod_date_raw) if pod_date_raw not in (None, "") else None
    delivery_date = first_non_empty(pod_date_raw, record.get("EstimatedAvailableDate"))
    eta = first_non_empty(record.get("EstimatedAvailableDate"), record.get("EstimatedDeliveryRange"))
    origin = first_non_empty(record.get("originName"), record.get("Origin"))
    destination = first_non_empty(record.get("destinationName"), record.get("Destination"))
    pieces = record.get("Pieces")
    weight = record.get("Weight")
    service_level = first_non_empty(record.get("ServiceLevel"), record.get("Service"))
    pod_name = first_non_empty(
        record.get("PodSignedBy"),
        record.get("PodName"),
        record.get("SignedBy"),
        record.get("Signature"),
    )

    events = _parse_forward_air_events(record)

    status = status_from_text(str(raw_status) if raw_status else None, FORWARD_AIR_CONFIG.status_map)
    if status == "UNKNOWN" and events:
        for ev in (events[0], events[-1]):
            candidate = status_from_text(
                " ".join(part for part in (ev.status, ev.description) if part),
                FORWARD_AIR_CONFIG.status_map,
            )
            if candidate != "UNKNOWN":
                status = candidate
                break

    return TrackingResult(
        reference=reference,
        ref_type="PRO",
        carrier_code=FORWARD_AIR_CONFIG.code,
        bill_to=str(resolve_job_bill_to(job)),
        status=status,
        raw_status=str(raw_status) if raw_status else None,
        delivered=status == "DELIVERED",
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


def build_forward_air_activity(
    job: TrackingJob,
    result: TrackingResult | None,
    ctx: ActivityContext,
) -> CarrierActivityPayload:
    """Build validated AddCarrierActivity payload preserving Forward Air local times and airportCode."""
    return build_activity_payload(
        job,
        result,
        ctx,
        preserve_event_offsets=True,
        preserve_pod_datetime=True,
        include_airport_code=True,
    )
