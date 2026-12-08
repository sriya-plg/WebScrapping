"""Pure Python FedEx Track v2 JSON -> TrackingResult -> CarrierActivityPayload mapping."""
from __future__ import annotations

import re
from typing import Any

from app.carriers.fedex.config import FEDEX_CONFIG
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

_US_CA_LOCATION_RX = re.compile(r"^(.+?),\s*([A-Z]{2})\b")
_OFFSET_SUFFIX_RX = re.compile(r"(?:[+-]\d{2}:?\d{2}|Z)$", re.I)
_NUMERIC_OFFSET_RX = re.compile(r"^[+-]\d{1,2}:?\d{2}$")


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _clean_timezone(value: Any) -> str | None:
    text = _clean_str(value)
    if not text or _NUMERIC_OFFSET_RX.match(text):
        return None
    return text


def _compose_city_state(city: Any, state: Any) -> str | None:
    parts = [part for part in (_clean_str(city), _clean_str(state)) if part]
    return ", ".join(parts) if parts else None


def _split_scan_location(location: str | None) -> tuple[str | None, str | None]:
    if not location:
        return None, None
    match = _US_CA_LOCATION_RX.match(location)
    if match:
        return match.group(1).strip(), match.group(2).strip()
    return None, None


def _compose_fedex_timestamp(date_val: Any, time_val: Any) -> str | None:
    date_str = _clean_str(date_val)
    time_str = _clean_str(time_val)
    if not date_str:
        return None
    if not time_str:
        return parse_loose_datetime(_OFFSET_SUFFIX_RX.sub("", date_str))
    clean_time = _OFFSET_SUFFIX_RX.sub("", time_str)
    return parse_loose_datetime(f"{date_str}T{clean_time}") or f"{date_str}T{clean_time}"


def _extract_package(raw: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}, {}
    output = raw.get("output")
    if isinstance(output, dict):
        packages = output.get("packages")
        if isinstance(packages, list) and packages and isinstance(packages[0], dict):
            return packages[0], raw
        return {}, raw
    return raw, raw


def _parse_fedex_events(pkg: dict[str, Any]) -> list[TrackingEvent]:
    scans = pkg.get("scanEventList")
    if not isinstance(scans, list):
        return []

    events: list[TrackingEvent] = []
    for item in scans:
        if not isinstance(item, dict):
            continue
        ts = _compose_fedex_timestamp(item.get("date"), item.get("time"))
        tz = first_non_empty(
            _clean_timezone(item.get("timezone")),
            _clean_timezone(item.get("timeZone")),
            _clean_timezone(item.get("tz")),
        )
        status_text = _clean_str(item.get("status"))
        details_text = _clean_str(item.get("scanDetails"))
        if status_text and details_text and details_text.casefold() != status_text.casefold():
            description = f"{status_text} - {details_text}"
        else:
            description = first_non_empty(status_text, details_text)
        code = first_non_empty(_clean_str(item.get("statusCD")), status_text)
        location = _clean_str(item.get("scanLocation"))
        city, state = _split_scan_location(location)

        events.append(
            TrackingEvent(
                timestamp=ts,
                description=description,
                location=location,
                status=status_text,
                code=code,
                timezone=tz,
                city=city,
                state=state,
            )
        )
    return events


def parse_fedex_response(raw: Any, job: TrackingJob) -> TrackingResult:
    """Parse one FedEx Track v2 `shipments` JSON payload into canonical TrackingResult."""
    pkg, root = _extract_package(raw)
    if not pkg or pkg.get("notFound") or pkg.get("invalid"):
        return TrackingResult(
            reference=job.search_value,
            ref_type="PRO",
            carrier_code=FEDEX_CONFIG.code,
            bill_to=str(job.carrier.bill_to),
            status="UNKNOWN",
            delivered=False,
            raw=root,
        )

    reference = str(
        first_non_empty(
            _clean_str(pkg.get("trackingNbr")),
            _clean_str(pkg.get("displayTrackingNbr")),
            job.search_value,
        )
        or job.search_value
    )
    raw_status = first_non_empty(
        _clean_str(pkg.get("keyStatus")),
        _clean_str(pkg.get("lastScanStatus")),
        _clean_str(pkg.get("subStatus")),
    )
    status_code = _clean_str(pkg.get("keyStatusCD")) or _clean_str(pkg.get("statusBarCD"))

    pickup_date = first_non_empty(
        _clean_str(pkg.get("pickupDt")),
        _clean_str(pkg.get("shipDt")),
        _clean_str(pkg.get("tenderedDt")),
    )
    act_delivery_dt = _clean_str(pkg.get("actDeliveryDt"))
    delivery_date = first_non_empty(
        act_delivery_dt,
        _clean_str(pkg.get("estDeliveryDt")),
    )
    eta = first_non_empty(
        _clean_str(pkg.get("estDeliveryDt")),
        _clean_str(get_path(pkg, "estDelTimeWindow.estDelTmWindowEnd", strip_offset=False)),
        _clean_str(get_path(pkg, "standardTransitDate.stdTransitDate", strip_offset=False)),
    )

    origin = first_non_empty(
        _compose_city_state(get_path(pkg, "shipperAddress.city"), get_path(pkg, "shipperAddress.stateOrProvinceCode")),
        _compose_city_state(get_path(pkg, "originAddress.city"), get_path(pkg, "originAddress.stateOrProvinceCode")),
    )
    destination = first_non_empty(
        _compose_city_state(get_path(pkg, "recipientAddress.city"), get_path(pkg, "recipientAddress.stateOrProvinceCode")),
        _compose_city_state(get_path(pkg, "destAddress.city"), get_path(pkg, "destAddress.stateOrProvinceCode")),
        _compose_city_state(pkg.get("actualDelAddrCity"), pkg.get("actualDelAddrStateCD")),
    )
    pieces = first_non_empty(_clean_str(pkg.get("totalPieces")), _clean_str(pkg.get("piecesPerShipment")))
    weight = first_non_empty(
        _clean_str(pkg.get("totalLbsWgt")),
        _clean_str(pkg.get("pkgLbsWgt")),
        _clean_str(pkg.get("totalKgsWgt")),
        _clean_str(pkg.get("pkgKgsWgt")),
    )
    service_level = first_non_empty(
        _clean_str(pkg.get("serviceDesc")),
        _clean_str(pkg.get("trackingCarrierDesc")),
        _clean_str(pkg.get("serviceCD")),
    )
    pod_name = first_non_empty(
        _clean_str(pkg.get("receivedByNm")),
        _clean_str(pkg.get("signedBy")),
    )

    events = _parse_fedex_events(pkg)

    status = status_from_text(status_code, FEDEX_CONFIG.status_map)
    if status == "UNKNOWN":
        status = status_from_text(raw_status, FEDEX_CONFIG.status_map)
    if status == "UNKNOWN" and events:
        for ev in (events[0], events[-1]):
            candidate = status_from_text(
                " ".join(part for part in (ev.code, ev.status, ev.description) if part),
                FEDEX_CONFIG.status_map,
            )
            if candidate != "UNKNOWN":
                status = candidate
                break
    if status == "UNKNOWN":
        if pkg.get("delivered") is True:
            status = "DELIVERED"
        elif pkg.get("exception") or pkg.get("delException") or pkg.get("shipmentException"):
            status = "EXCEPTION"
        elif pkg.get("inTransit"):
            status = "IN_TRANSIT"
        elif pkg.get("pickup"):
            status = "PICKED_UP"

    return TrackingResult(
        reference=reference,
        ref_type="PRO",
        carrier_code=FEDEX_CONFIG.code,
        bill_to=str(job.carrier.bill_to),
        status=status,
        raw_status=raw_status,
        delivered=status == "DELIVERED",
        pickup_date=pickup_date,
        delivery_date=delivery_date,
        eta=eta,
        origin=origin,
        destination=destination,
        pieces=pieces,
        weight=weight,
        service_level=service_level,
        pod_name=pod_name,
        pod_datetime=act_delivery_dt,
        events=events,
        raw=root,
    )


def build_fedex_activity(
    job: TrackingJob,
    result: TrackingResult | None,
    ctx: ActivityContext,
) -> CarrierActivityPayload:
    """Build validated AddCarrierActivity payload with FedEx local event times and city/state."""
    return build_activity_payload(
        job,
        result,
        ctx,
        preserve_event_offsets=True,
        pod_datetime_source_only=True,
        include_city_state=True,
    )
