"""Pure Python NGT (Cuda Cartage TMS) GraphQL JSON -> TrackingResult -> CarrierActivityPayload."""
from __future__ import annotations

from typing import Any

from app.carriers.ngt.config import NGT_CONFIG
from app.carriers.shared.bill_to import resolve_job_bill_to
from app.carriers.shared.parsing import (
    compose_city_state,
    first_non_empty,
    get_path,
    infer_status_from_events,
    parse_loose_datetime,
    status_from_text,
)
from app.models import TrackingEvent, TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload, build_activity_payload


def _extract_shipment(raw: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}, {}
    data = raw.get("data")
    if isinstance(data, dict) and isinstance(data.get("shipment"), dict):
        return data["shipment"], raw
    if isinstance(raw.get("shipment"), dict):
        return raw["shipment"], raw
    return raw, raw


def _service_location(service: Any) -> tuple[str | None, str | None, str | None, Any, Any]:
    if not isinstance(service, dict):
        return None, None, None, None, None
    addr = get_path(service, "contact.address")
    if not isinstance(addr, dict):
        addr = {}
    city = addr.get("city")
    state = addr.get("state")
    loc = compose_city_state(city, state) or get_path(service, "contact.locationName")
    return (
        str(loc) if loc else None,
        str(city) if city else None,
        str(state) if state else None,
        addr.get("latitude"),
        addr.get("longitude"),
    )


def _event_geo_for_name(
    name: str,
    origin_geo: tuple[str | None, str | None, str | None, Any, Any],
    dest_geo: tuple[str | None, str | None, str | None, Any, Any],
) -> tuple[str | None, str | None, str | None, Any, Any]:
    lowered = name.lower()
    if any(tok in lowered for tok in ("deliver", "ofd", "pod", "drop")):
        return dest_geo
    if any(tok in lowered for tok in ("pickup", "pick up", "dpu", "pup", "created", "bol")):
        return origin_geo
    return (None, None, None, None, None)


def _parse_ngt_events(shipment: dict[str, Any]) -> list[TrackingEvent]:
    origin_geo = _service_location(shipment.get("originService"))
    dest_geo = _service_location(shipment.get("destinationService"))
    org_tz = get_path(shipment, "organization.timezone")

    events: list[TrackingEvent] = []
    status_history = shipment.get("statusHistory")
    if isinstance(status_history, list):
        for item in status_history:
            if not isinstance(item, dict):
                continue
            ts = parse_loose_datetime(item.get("updatedAt")) if item.get("updatedAt") else None
            name = item.get("name")
            code = first_non_empty(item.get("code"), name)
            loc, city, state, lat, lng = _event_geo_for_name(f"{code or ''} {name or ''}", origin_geo, dest_geo)
            events.append(
                TrackingEvent(
                    timestamp=ts,
                    description=str(name) if name is not None else None,
                    status=str(name) if name is not None else None,
                    code=str(code) if code is not None else None,
                    location=loc,
                    city=city,
                    state=state,
                    timezone=str(org_tz) if org_tz else None,
                    lat=lat,
                    long=lng,
                )
            )

    milestones = shipment.get("milestoneEvents")
    if isinstance(milestones, list):
        for item in milestones:
            if not isinstance(item, dict):
                continue
            raw_ts = first_non_empty(item.get("timestamp"), item.get("createdAt"))
            ts = parse_loose_datetime(raw_ts) if raw_ts else None
            name = item.get("name")
            tz = first_non_empty(item.get("timezone"), org_tz)
            loc, city, state, lat, lng = _event_geo_for_name(str(name or ""), origin_geo, dest_geo)
            events.append(
                TrackingEvent(
                    timestamp=ts,
                    description=str(name) if name is not None else None,
                    status=str(name) if name is not None else None,
                    code=str(name) if name is not None else None,
                    location=loc,
                    city=city,
                    state=state,
                    timezone=str(tz) if tz else None,
                    lat=lat,
                    long=lng,
                )
            )

    unique: dict[tuple[Any, ...], TrackingEvent] = {}
    for ev in events:
        key = (ev.code, ev.description, ev.timestamp)
        unique[key] = ev
    return sorted(unique.values(), key=lambda ev: ev.timestamp or "")


def parse_ngt_response(raw: Any, job: TrackingJob) -> TrackingResult:
    """Parse one NGT `query Shipment` GraphQL payload into canonical TrackingResult."""
    shipment, root = _extract_shipment(raw)
    if not shipment or shipment.get("notFound"):
        return TrackingResult(
            reference=job.search_value,
            ref_type="PRO",
            carrier_code=NGT_CONFIG.code,
            bill_to=str(resolve_job_bill_to(job)),
            status="UNKNOWN",
            delivered=False,
            raw=root,
        )

    reference = str(
        first_non_empty(
            shipment.get("referenceNumber"),
            shipment.get("proNumber"),
            shipment.get("internalNumber"),
            job.search_value,
        )
        or job.search_value
    )
    status_code = get_path(shipment, "status.code")
    raw_status = first_non_empty(get_path(shipment, "status.name"), status_code)

    origin, _, _, _, _ = _service_location(shipment.get("originService"))
    destination, _, _, _, _ = _service_location(shipment.get("destinationService"))
    service_level = shipment.get("designationType")
    pod_name = shipment.get("podName")

    events = _parse_ngt_events(shipment)

    status = status_from_text(str(status_code) if status_code else None, NGT_CONFIG.status_map)
    if status == "UNKNOWN":
        status = status_from_text(str(raw_status) if raw_status else None, NGT_CONFIG.status_map)
    if status == "UNKNOWN" and events:
        status = infer_status_from_events(events, NGT_CONFIG.status_map)

    pickup_date: str | None = None
    delivery_date: str | None = None
    pod_datetime: str | None = None
    for ev in events:
        ev_key = f"{ev.code or ''} {ev.status or ''}".upper()
        if not pickup_date and ("PUP" in ev_key or "PICKED_UP" in ev_key or "PICKED UP" in ev_key):
            pickup_date = ev.timestamp
        if "DELIVERED" in ev_key or ev.code == "DEL":
            delivery_date = ev.timestamp
            pod_datetime = ev.timestamp

    return TrackingResult(
        reference=reference,
        ref_type="PRO",
        carrier_code=NGT_CONFIG.code,
        bill_to=str(resolve_job_bill_to(job)),
        status=status,
        raw_status=str(raw_status) if raw_status else None,
        delivered=status == "DELIVERED",
        pickup_date=pickup_date,
        delivery_date=delivery_date,
        origin=origin,
        destination=destination,
        service_level=str(service_level) if service_level is not None else None,
        pod_name=str(pod_name) if pod_name not in (None, "") else None,
        pod_datetime=pod_datetime,
        events=events,
        raw=root,
    )


def build_ngt_activity(
    job: TrackingJob,
    result: TrackingResult | None,
    ctx: ActivityContext,
) -> CarrierActivityPayload:
    """Build validated AddCarrierActivity payload for NGT shipments."""
    return build_activity_payload(
        job,
        result,
        ctx,
        preserve_event_offsets=True,
        pod_datetime_source_only=True,
        include_city_state=True,
    )
