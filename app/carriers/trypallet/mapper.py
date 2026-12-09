"""Pure Python TryPallet GraphQL JSON -> TrackingResult -> CarrierActivityPayload mapping.

Zero I/O, zero browser/network dependencies. Shared across all TryPallet carriers
(`SPEC`, `AIRP`, `EAST`, `BATO`) with per-carrier status map and timezone overrides.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from app.carriers.shared.parsing import first_non_empty, status_from_text
from app.models import TrackingEvent, TrackingJob, TrackingResult
from app.tms.payload import (
    SCRAPE_ERROR,
    SCRAPE_MAP_FAILED,
    SCRAPE_NO_RESPONSE,
    SCRAPE_NOT_FOUND,
    SCRAPE_OK,
    ActivityContext,
    CarrierActivityPayload,
    backend_ml_status,
    build_activity_payload,
)

# All 8 GraphQL OrderStatus enum values -> canonical TrackingResult.status.
# FINALIZED and INVOICED represent post-delivery accounting states and MUST map to DELIVERED.
DEFAULT_ORDER_STATUS_MAP: dict[str, str] = {
    "CREATED": "BOOKED",
    "IN_PROGRESS": "IN_TRANSIT",
    "DELIVERED": "DELIVERED",
    "FINALIZED": "DELIVERED",
    "INVOICED": "DELIVERED",
    "ON_HOLD": "EXCEPTION",
    "HAS_ISSUE": "EXCEPTION",
    "CANCELLED": "EXCEPTION",
}

# All 36 GraphQL OrderDetailedStatus enum values -> canonical TrackingResult.status.
# DELIVERED, COMPLETE, CHARGES_FINALIZED, ON_INVOICE, INVOICE_POSTED MUST map to DELIVERED.
DEFAULT_DETAILED_STATUS_MAP: dict[str, str] = {
    "CREATING": "BOOKED",
    "CREATED": "BOOKED",
    "PLANNED": "BOOKED",
    "PARTIALLY_PLANNED": "BOOKED",
    "PICKUP_SCHEDULED": "BOOKED",
    "RECOVERY_SCHEDULED": "BOOKED",
    "TRANSFER_SCHEDULED": "BOOKED",
    "DELIVERY_SCHEDULED": "IN_TRANSIT",
    "OUT_FOR_PICKUP": "IN_TRANSIT",
    "OUT_FOR_RECOVERY": "IN_TRANSIT",
    "OUT_FOR_TRANSFER": "IN_TRANSIT",
    "PICKED": "PICKED_UP",
    "PARTIALLY_PICKED": "PICKED_UP",
    "RECEIVED": "PICKED_UP",
    "RECEIVED_AT_ORIGIN": "PICKED_UP",
    "ON_HAND": "IN_TRANSIT",
    "PARTIALLY_ON_HAND": "IN_TRANSIT",
    "LOADED": "IN_TRANSIT",
    "PARTIALLY_LOADED": "IN_TRANSIT",
    "IN_PROGRESS": "IN_TRANSIT",
    "IN_TRANSIT": "IN_TRANSIT",
    "PARTIALLY_IN_TRANSIT": "IN_TRANSIT",
    "ARRIVED": "IN_TRANSIT",
    "OUT_FOR_DELIVERY": "OUT_FOR_DELIVERY",
    "PARTIALLY_OUT_FOR_DELIVERY": "OUT_FOR_DELIVERY",
    "PARTIALLY_DELIVERED": "IN_TRANSIT",
    "DELIVERED": "DELIVERED",
    "COMPLETE": "DELIVERED",
    "CHARGES_FINALIZED": "DELIVERED",
    "ON_INVOICE": "DELIVERED",
    "INVOICE_POSTED": "DELIVERED",
    "ATTEMPTED": "EXCEPTION",
    "ON_HOLD": "EXCEPTION",
    "OSD": "EXCEPTION",
    "BILLING_ISSUES": "EXCEPTION",
    "CANCELLED": "EXCEPTION",
}

_DELIVERED_ORDER_STATUSES = frozenset({"DELIVERED", "FINALIZED", "INVOICED"})
_DELIVERED_DETAILED_STATUSES = frozenset(
    {"DELIVERED", "COMPLETE", "CHARGES_FINALIZED", "ON_INVOICE", "INVOICE_POSTED"}
)
_INBOUND_STOP_TYPES = frozenset({"PICKUP", "RECOVERY", "PARTNER_CARRIER_PICKUP"})
_OUTBOUND_STOP_TYPES = frozenset({"DELIVERY", "TRANSFER", "PARTNER_CARRIER_DROPOFF"})
_NON_REGULAR_SHIPMENT_TYPES = frozenset({"LINE_HAUL", "ORDER_CHARGES"})

_SPACED_STATION_PREFIX_RX = re.compile(r"^[A-Z]{3}[\s-]+(?=\d)")
_UNSPACED_STATION_PREFIX_RX = re.compile(r"^[A-Z]{3}(?=\d{4,})")
_WHITESPACE_RX = re.compile(r"\s+")
_COMPACT_SEP_RX = re.compile(r"[\s-]+")

_IGNORED_ORDER_EVENT_TYPES = frozenset({"ORDER_SNAPSHOT"})
_IGNORED_ORDER_EVENT_SUFFIXES = (
    "_NOTIFICATION_EMAIL",
    "_NOTIFICATION_SMS",
    "_NOTIFICATION_TEXT",
    "_NOTIFICATION",
    "_WEBHOOK",
)

_STATUS_TO_SCRAPE_OUTCOME: dict[str, str] = {
    "ok": SCRAPE_OK,
    "found": SCRAPE_OK,
    "captured": SCRAPE_OK,
    "not_found": SCRAPE_NOT_FOUND,
    "no_response": SCRAPE_NO_RESPONSE,
    "missing": SCRAPE_NO_RESPONSE,
    "map_failed": SCRAPE_MAP_FAILED,
    "error": SCRAPE_ERROR,
}


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_utc_datetime(value: Any) -> str | None:
    """Parse an ISO-8601 timestamp into UTC `YYYY-MM-DDTHH:MM:SSZ` without inventing fallback times."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _time_sort_key(ts: str | None) -> tuple[int, float | str]:
    if ts:
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return (0, dt.timestamp())
        except ValueError:
            pass
    return (1, ts or "")


def _unwrap_order(order_data: Any) -> dict[str, Any]:
    if not isinstance(order_data, dict):
        return {}
    if isinstance(order_data.get("data"), dict):
        nested = order_data["data"].get("order")
        if isinstance(nested, dict):
            return nested
    if isinstance(order_data.get("order"), dict):
        return order_data["order"]
    if isinstance(order_data.get("node"), dict):
        return order_data["node"]
    return order_data


def _order_fields(order: dict[str, Any]) -> dict[str, Any]:
    sof = order.get("standardOrderFields")
    if isinstance(sof, dict):
        return sof
    fields = order.get("fields")
    if isinstance(fields, dict):
        return fields
    return {}


def _shipment_fields(shipment: dict[str, Any]) -> dict[str, Any]:
    ssf = shipment.get("standardShipmentFields")
    if isinstance(ssf, dict):
        return ssf
    fields = shipment.get("fields")
    if isinstance(fields, dict):
        return fields
    return {}


def _has_meaningful_address(address: Any) -> bool:
    if not isinstance(address, dict):
        return False
    return any(
        _clean_str(address.get(key)) is not None
        for key in ("city", "state", "line1", "name", "zip")
    )


def _format_location(address: Any) -> str | None:
    if not _has_meaningful_address(address):
        return None
    city = _clean_str(address.get("city"))
    state = _clean_str(address.get("state"))
    if city and state:
        return f"{city}, {state}"
    return first_non_empty(city, state, _clean_str(address.get("name")), _clean_str(address.get("line1")))


def _extract_address_dict(address: Any) -> dict[str, Any] | None:
    if not _has_meaningful_address(address):
        return None
    return {
        "name": _clean_str(address.get("name")),
        "line1": _clean_str(address.get("line1")),
        "line2": _clean_str(address.get("line2")),
        "city": _clean_str(address.get("city")),
        "state": _clean_str(address.get("state")),
        "zip": _clean_str(address.get("zip")),
        "country": _clean_str(address.get("country")),
        "latitude": address.get("latitude"),
        "longitude": address.get("longitude"),
    }


def _regular_shipments(order: dict[str, Any]) -> list[dict[str, Any]]:
    shipments = order.get("shipments")
    if not isinstance(shipments, list):
        return []
    regular: list[dict[str, Any]] = []
    for shipment in shipments:
        if not isinstance(shipment, dict):
            continue
        ship_type = str(shipment.get("shipmentType") or "REGULAR").strip().upper()
        if ship_type in _NON_REGULAR_SHIPMENT_TYPES:
            continue
        legs = shipment.get("legs")
        if not isinstance(legs, list) or not legs:
            continue
        regular.append(shipment)
    return regular


def _collect_stops(order: dict[str, Any], default_timezone: str) -> list[dict[str, Any]]:
    company = order.get("company") if isinstance(order.get("company"), dict) else {}
    company_tz = _clean_str(company.get("timeZone"))
    stops: list[dict[str, Any]] = []

    for shipment in _regular_shipments(order):
        ssf = _shipment_fields(shipment)
        ship_dir = str(ssf.get("pickupOrDelivery") or "").strip().upper()
        ship_uuid = _clean_str(shipment.get("uuid"))
        legs = shipment.get("legs") or []
        for leg in legs:
            if not isinstance(leg, dict):
                continue
            end_stop = leg.get("endStop")
            if not isinstance(end_stop, dict):
                continue
            stop_type = str(end_stop.get("stopType") or ship_dir or "").strip().upper()
            address = end_stop.get("address") if isinstance(end_stop.get("address"), dict) else None
            valid_addr = address if _has_meaningful_address(address) else None
            stop_tz = first_non_empty(
                _clean_str(end_stop.get("timeZone")),
                _clean_str(end_stop.get("localTimeZone")),
                _clean_str(valid_addr.get("timeZone")) if valid_addr else None,
                company_tz,
                default_timezone,
            )
            stops.append(
                {
                    "shipment": shipment,
                    "shipment_uuid": ship_uuid,
                    "shipment_fields": ssf,
                    "leg": leg,
                    "stop": end_stop,
                    "stop_type": stop_type,
                    "stop_status": str(end_stop.get("status") or "").strip().upper(),
                    "address": valid_addr,
                    "location": _format_location(valid_addr),
                    "timezone": stop_tz,
                    "arrived_at": _normalize_utc_datetime(end_stop.get("arrivedAt")),
                    "completed_at": _normalize_utc_datetime(
                        first_non_empty(end_stop.get("completedAt"), end_stop.get("driverCompletedAt"))
                    ),
                    "driver_completed_at": _normalize_utc_datetime(end_stop.get("driverCompletedAt")),
                    "appointment_time": _normalize_utc_datetime(end_stop.get("appointmentTime")),
                    "end_appointment_time": _normalize_utc_datetime(end_stop.get("endAppointmentTime")),
                    "eta_arrival_time": _normalize_utc_datetime(end_stop.get("etaArrivalTime")),
                    "eta_finish_time": _normalize_utc_datetime(end_stop.get("etaFinishTime")),
                    "pod_signee": _clean_str(end_stop.get("proofOfDeliverySignee")),
                }
            )
    return stops


def _extract_eta_from_arg(eta_data: dict[str, Any] | None, preferred_shipment_uuids: list[str]) -> str | None:
    if not isinstance(eta_data, dict) or not eta_data:
        return None

    def _from_eta_obj(obj: Any) -> str | None:
        if not isinstance(obj, dict):
            return None
        if isinstance(obj.get("data"), dict):
            obj = obj["data"].get("etaForCustomerPortal")
        elif isinstance(obj.get("etaForCustomerPortal"), dict):
            obj = obj["etaForCustomerPortal"]
        if not isinstance(obj, dict):
            return None
        return _normalize_utc_datetime(first_non_empty(obj.get("arrivalTime"), obj.get("finishTime")))

    direct = _from_eta_obj(eta_data)
    if direct:
        return direct

    for ship_uuid in preferred_shipment_uuids:
        if ship_uuid in eta_data:
            val = _from_eta_obj(eta_data[ship_uuid])
            if val:
                return val

    for value in eta_data.values():
        val = _from_eta_obj(value)
        if val:
            return val
    return None


def _extract_driver_name(order: dict[str, Any], stops: list[dict[str, Any]]) -> str | None:
    def _name_from_driver(drv: Any) -> str | None:
        if not isinstance(drv, dict):
            return None
        display = _clean_str(drv.get("displayName"))
        if display:
            return display
        user = drv.get("user") if isinstance(drv.get("user"), dict) else None
        if user:
            parts = [p for p in (_clean_str(user.get("firstName")), _clean_str(user.get("lastName"))) if p]
            if parts:
                return " ".join(parts)
            return first_non_empty(_clean_str(user.get("displayName")), _clean_str(user.get("name")))
        return None

    for item in stops:
        leg = item["leg"]
        drivers = leg.get("drivers")
        if isinstance(drivers, list):
            for drv in drivers:
                name = _name_from_driver(drv)
                if name:
                    return name
        leg_driver_maps = leg.get("legDriverMaps")
        if isinstance(leg_driver_maps, list):
            for ldm in leg_driver_maps:
                if isinstance(ldm, dict):
                    name = _name_from_driver(ldm.get("driver"))
                    if name:
                        return name
        stop = item["stop"]
        route_slot = stop.get("routeSlot") if isinstance(stop.get("routeSlot"), dict) else None
        route = route_slot.get("route") if route_slot and isinstance(route_slot.get("route"), dict) else None
        if route:
            name = _name_from_driver(route.get("driver"))
            if name:
                return name
    return None


def _extract_equipment(order: dict[str, Any], stops: list[dict[str, Any]]) -> str | None:
    def _name_from_equip(eq: Any) -> str | None:
        if isinstance(eq, str):
            return _clean_str(eq)
        if not isinstance(eq, dict):
            return None
        return first_non_empty(_clean_str(eq.get("name")), _clean_str(eq.get("type")))

    for item in stops:
        stop = item["stop"]
        name = _name_from_equip(stop.get("equipment"))
        if name:
            return name
        route_slot = stop.get("routeSlot") if isinstance(stop.get("routeSlot"), dict) else None
        route = route_slot.get("route") if route_slot and isinstance(route_slot.get("route"), dict) else None
        if route and isinstance(route.get("equipments"), list):
            for eq in route["equipments"]:
                name = _name_from_equip(eq)
                if name:
                    return name

    vehicle_type = order.get("vehicleType")
    if isinstance(vehicle_type, dict):
        return _clean_str(vehicle_type.get("name"))
    return _clean_str(vehicle_type)


def _normalize_documents(documents: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    if documents is None:
        return None
    cleaned: list[dict[str, Any]] = []
    seen_uuids: set[str] = set()
    for doc in documents:
        if not isinstance(doc, dict):
            continue
        if doc.get("isDeleted") is True:
            continue
        doc_uuid = _clean_str(doc.get("uuid"))
        if doc_uuid and doc_uuid in seen_uuids:
            continue
        if doc_uuid:
            seen_uuids.add(doc_uuid)
        cleaned.append(
            {
                "uuid": doc_uuid,
                "type": _clean_str(doc.get("type")),
                "file_name": _clean_str(doc.get("fileName")),
                "name": _clean_str(doc.get("name")),
                "file_type": _clean_str(doc.get("fileType")),
                "created_at": _normalize_utc_datetime(doc.get("createdAt")),
                "uploaded_at": _normalize_utc_datetime(doc.get("uploadedAt")),
                "signer_name": _clean_str(doc.get("signerName")),
            }
        )
    return cleaned


def _extract_pieces_and_weight(order: dict[str, Any], regular_shipments: list[dict[str, Any]]) -> tuple[int | None, float | None]:
    packages = order.get("packages") if isinstance(order.get("packages"), list) else []

    pieces: int | None = None
    p_from_pkg = order.get("pieceCountFromPackages")
    if isinstance(p_from_pkg, (int, float)) and p_from_pkg > 0:
        pieces = int(p_from_pkg)
    elif packages:
        pkg_qty = sum(
            int(pkg.get("quantity") or 0)
            for pkg in packages
            if isinstance(pkg, dict) and isinstance(pkg.get("quantity"), (int, float))
        )
        if pkg_qty > 0:
            pieces = pkg_qty
    if pieces is None:
        p_count = order.get("pieceCount")
        if isinstance(p_count, (int, float)) and p_count > 0:
            pieces = int(p_count)

    weight: float | None = None
    order_weight = order.get("weight")
    if isinstance(order_weight, (int, float)) and order_weight > 0:
        weight = float(order_weight)
    elif packages:
        pkg_weight = sum(
            float(pkg.get("weight") or 0)
            for pkg in packages
            if isinstance(pkg, dict) and isinstance(pkg.get("weight"), (int, float))
        )
        if pkg_weight > 0:
            weight = pkg_weight
    if weight is None:
        for shipment in regular_shipments:
            ssf = _shipment_fields(shipment)
            w = ssf.get("weight")
            if isinstance(w, (int, float)) and w > 0:
                weight = float(w)
                break

    return pieces, weight


def _collect_piece_timestamps(order: dict[str, Any]) -> tuple[str | None, str | None]:
    picked_dates: list[str] = []
    delivered_dates: list[str] = []
    packages = order.get("packages") if isinstance(order.get("packages"), list) else []
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        pieces = pkg.get("pieces")
        if not isinstance(pieces, list):
            continue
        for piece in pieces:
            if not isinstance(piece, dict):
                continue
            p_at = _normalize_utc_datetime(piece.get("pickedUpAt"))
            if p_at:
                picked_dates.append(p_at)
            d_at = _normalize_utc_datetime(piece.get("deliveredAt"))
            if d_at:
                delivered_dates.append(d_at)
    picked = min(picked_dates) if picked_dates else None
    delivered = max(delivered_dates) if delivered_dates else None
    return picked, delivered


def normalize_reference(value: str | None, *, strip_station_prefix: bool = True) -> str:
    """Normalize a TryPallet HAWB/MAWB/order reference for deterministic comparison.

    Handles station-prefixed HAWB variants observed across SPEC/AIRP/EAST/BATO:
      - Spaced 3-letter station prefix: ``"DFW 23707228"`` -> ``"23707228"``,
        ``"DFW 139112200A"`` -> ``"139112200A"``
      - Unspaced 3-letter station prefix followed by digits (BATO):
        ``"DFW23706511"`` -> ``"23706511"``
      - Plain numeric (EAST/SPEC/BATO): ``"23707161"`` -> ``"23707161"``
    """
    if value is None:
        return ""
    collapsed = _WHITESPACE_RX.sub(" ", str(value).strip()).upper()
    if not collapsed:
        return ""
    if not strip_station_prefix:
        return collapsed
    stripped = _SPACED_STATION_PREFIX_RX.sub("", collapsed)
    if stripped == collapsed:
        stripped = _UNSPACED_STATION_PREFIX_RX.sub("", collapsed)
    return stripped.strip()


def _compact_reference(value: str | None, *, strip_station_prefix: bool) -> str:
    norm = normalize_reference(value, strip_station_prefix=strip_station_prefix)
    return _COMPACT_SEP_RX.sub("", norm) if norm else ""


def _node_reference_groups(node: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    sof = _order_fields(node)
    hawbs = [
        val
        for val in (
            _clean_str(sof.get("shipperBillOfLadingNumber")),
            _clean_str(sof.get("hawb")),
            _clean_str(sof.get("houseAirwayBillOfLadingNumber")),
        )
        if val
    ]
    mawb_and_name = [
        val
        for val in (
            _clean_str(sof.get("masterAirwayBillOfLadingNumber")),
            _clean_str(node.get("name")),
        )
        if val
    ]
    refs: list[str] = []
    po = _clean_str(sof.get("purchaseOrderNumber"))
    if po:
        refs.append(po)
    raw_refs = node.get("refNumbers")
    if isinstance(raw_refs, list):
        for item in raw_refs:
            cleaned = _clean_str(item)
            if cleaned:
                refs.append(cleaned)
    for key in (
        "secondaryRefNumber",
        "tertiaryRefNumber",
        "quaternaryRefNumber",
        "quinaryRefNumber",
    ):
        cleaned = _clean_str(node.get(key))
        if cleaned:
            refs.append(cleaned)
    return hawbs, mawb_and_name, refs


def select_matching_order(
    edges: list[dict[str, Any]],
    search_value: str,
    *,
    strip_station_prefix: bool = True,
) -> dict[str, Any] | None:
    """Rank and select the best matching TryPallet order node from GraphQL search edges.

    Priority order:
      1) Exact case-insensitive HAWB match
      2) Normalized (station-prefix-stripped) exact HAWB match
      3) Exact case-insensitive MAWB or order ``name`` match
      4) Normalized exact MAWB or order ``name`` match
      5) Exact case-insensitive PO / reference number match
      6) Normalized exact PO / reference number match

    Letter-suffixed orders (e.g. ``"DFW 139112200A"``) never match unsuffixed queries
    (e.g. ``"139112200"``). Returns ``None`` if no legitimate match exists.
    """
    if not edges or not search_value:
        return None
    query_exact = normalize_reference(search_value, strip_station_prefix=False)
    if not query_exact:
        return None
    query_norm = normalize_reference(search_value, strip_station_prefix=strip_station_prefix)
    query_compact = _compact_reference(search_value, strip_station_prefix=strip_station_prefix)

    best_rank: tuple[int, int] | None = None
    best_node: dict[str, Any] | None = None

    for idx, item in enumerate(edges):
        if not isinstance(item, dict):
            continue
        node = item["node"] if isinstance(item.get("node"), dict) else item
        if not isinstance(node, dict):
            continue

        hawbs, mawb_and_name, refs = _node_reference_groups(node)

        def _tier_match(candidates: list[str], exact_rank: int, norm_rank: int) -> int | None:
            for cand in candidates:
                cand_exact = normalize_reference(cand, strip_station_prefix=False)
                if cand_exact == query_exact:
                    return exact_rank
            if strip_station_prefix:
                for cand in candidates:
                    cand_norm = normalize_reference(cand, strip_station_prefix=True)
                    if cand_norm == query_norm:
                        return norm_rank
                for cand in candidates:
                    cand_compact = _compact_reference(cand, strip_station_prefix=True)
                    if cand_compact and cand_compact == query_compact:
                        return norm_rank
            return None

        rank: int | None = _tier_match(hawbs, 1, 2)
        if rank is None:
            rank = _tier_match(mawb_and_name, 3, 4)
        if rank is None:
            rank = _tier_match(refs, 5, 6)

        if rank is not None:
            score = (rank, idx)
            if best_rank is None or score < best_rank:
                best_rank = score
                best_node = node

    return best_node


def extract_trypallet_summary(
    order_data: dict[str, Any],
    *,
    default_timezone: str = "America/New_York",
    eta_data: dict[str, Any] | None = None,
    documents: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Extract all verified TryPallet order fields into a clean, JSON-serializable summary.

    Missing or absent values remain ``None`` (or ``[]`` for list fields) and are never fabricated.
    """
    order = _unwrap_order(order_data)
    sof = _order_fields(order)
    regular_shipments = _regular_shipments(order)
    stops = _collect_stops(order, default_timezone)

    inbound_stops = [s for s in stops if s["stop_type"] in _INBOUND_STOP_TYPES]
    delivery_stops = [s for s in stops if s["stop_type"] == "DELIVERY"]
    transfer_stops = [s for s in stops if s["stop_type"] in {"TRANSFER", "PARTNER_CARRIER_DROPOFF"}]
    outbound_stops = [s for s in stops if s["stop_type"] in _OUTBOUND_STOP_TYPES]

    # Origin: inbound stop address -> regular shipment shipperAddress -> defaultShipperStop.
    origin_addr: dict[str, Any] | None = None
    for s in inbound_stops:
        if s["address"]:
            origin_addr = s["address"]
            break
    if origin_addr is None:
        for shipment in regular_shipments:
            if _has_meaningful_address(shipment.get("shipperAddress")):
                origin_addr = shipment["shipperAddress"]
                break
    if origin_addr is None:
        default_shipper = sof.get("defaultShipperStop")
        if isinstance(default_shipper, dict) and _has_meaningful_address(default_shipper.get("address")):
            origin_addr = default_shipper["address"]

    # Destination: DELIVERY stop -> TRANSFER/DROPOFF stop -> outbound shipment consigneeAddress.
    # Never read consigneeAddress from PICKUP/RECOVERY shipments (TryPallet mirrors pickup address there).
    dest_addr: dict[str, Any] | None = None
    for s in reversed(delivery_stops):
        if s["address"]:
            dest_addr = s["address"]
            break
    if dest_addr is None:
        for s in reversed(transfer_stops):
            if s["address"]:
                dest_addr = s["address"]
                break
    if dest_addr is None:
        for shipment in reversed(regular_shipments):
            ssf = _shipment_fields(shipment)
            ship_dir = str(ssf.get("pickupOrDelivery") or "").strip().upper()
            if ship_dir in _OUTBOUND_STOP_TYPES and _has_meaningful_address(shipment.get("consigneeAddress")):
                dest_addr = shipment["consigneeAddress"]
                break
    if dest_addr is None:
        default_consignee = sof.get("defaultConsigneeStop")
        if isinstance(default_consignee, dict) and _has_meaningful_address(default_consignee.get("address")):
            dest_addr = default_consignee["address"]

    raw_status = _clean_str(order.get("status"))
    raw_detailed = first_non_empty(
        _clean_str(order.get("detailedStatusV2")),
        _clean_str(order.get("detailedStatus")),
    )
    order_completed = (
        (raw_status or "").upper() in _DELIVERED_ORDER_STATUSES
        or (raw_detailed or "").upper() in _DELIVERED_DETAILED_STATUSES
    )

    piece_picked_at, piece_delivered_at = _collect_piece_timestamps(order)

    # Pickup date: actual completion on inbound stop, or order.pickedDate / piece.pickedUpAt.
    pickup_date: str | None = None
    for s in inbound_stops:
        if s["completed_at"]:
            pickup_date = s["completed_at"]
            break
    if pickup_date is None:
        pickup_date = first_non_empty(
            _normalize_utc_datetime(order.get("pickedDate")),
            piece_picked_at,
            _normalize_utc_datetime(order.get("dateMarkedReceivedAtOrigin")),
        )

    # Delivery date & POD: strictly from actual completed stops (never planned standardShipmentFields.deliveryDate).
    pod_stop: dict[str, Any] | None = None
    if delivery_stops:
        for s in reversed(delivery_stops):
            if s["stop_status"] == "COMPLETED" or s["completed_at"] or s["pod_signee"]:
                pod_stop = s
                break
    elif transfer_stops:
        for s in reversed(transfer_stops):
            if s["stop_status"] == "COMPLETED" or s["completed_at"] or s["pod_signee"]:
                pod_stop = s
                break
    elif stops and order_completed:
        for s in reversed(stops):
            has_pod_flag = bool(
                s["pod_signee"]
                or s["shipment"].get("hasSignedPOD")
                or order.get("hasDriverPod")
            )
            if (s["stop_status"] == "COMPLETED" or s["completed_at"]) and has_pod_flag:
                pod_stop = s
                break

    pod_name = pod_stop["pod_signee"] if pod_stop else None
    pod_datetime = pod_stop["completed_at"] if pod_stop else None

    delivery_date: str | None = None
    if delivery_stops:
        for s in reversed(delivery_stops):
            if s["completed_at"]:
                delivery_date = s["completed_at"]
                break
        if delivery_date is None:
            delivery_date = piece_delivered_at
    elif transfer_stops and order_completed:
        for s in reversed(transfer_stops):
            if s["completed_at"]:
                delivery_date = s["completed_at"]
                break
    elif piece_delivered_at:
        delivery_date = piece_delivered_at

    # ETA: live etaForCustomerPortal -> stop eta -> outbound appointment/planned delivery/deadline.
    preferred_eta_uuids = [s["shipment_uuid"] for s in outbound_stops if s["shipment_uuid"]]
    if not preferred_eta_uuids:
        preferred_eta_uuids = [s["shipment_uuid"] for s in stops if s["shipment_uuid"]]
    eta = _extract_eta_from_arg(eta_data, preferred_eta_uuids)
    if eta is None:
        eta_pool = outbound_stops or stops
        for s in reversed(eta_pool):
            candidate = first_non_empty(
                s["eta_arrival_time"],
                s["eta_finish_time"],
                s["appointment_time"],
                s["end_appointment_time"],
                _normalize_utc_datetime(s["shipment_fields"].get("deliveryDate")),
                _normalize_utc_datetime(s["shipment_fields"].get("deadlineDate")),
            )
            if candidate:
                eta = candidate
                break

    # Carrier & Customer.
    company = order.get("company") if isinstance(order.get("company"), dict) else {}
    company_name = _clean_str(company.get("name"))
    company_uuid = _clean_str(company.get("uuid"))
    company_scac = _clean_str(company.get("standardCarrierAlphaCode"))
    carrier_info = (
        {
            "name": company_name,
            "uuid": company_uuid,
            "scac": company_scac,
        }
        if any((company_name, company_uuid, company_scac))
        else None
    )

    contact = order.get("contact") if isinstance(order.get("contact"), dict) else {}
    contact_name = _clean_str(contact.get("displayName"))
    contact_uuid = _clean_str(contact.get("uuid"))
    customer_info = (
        {"name": contact_name, "uuid": contact_uuid}
        if any((contact_name, contact_uuid))
        else None
    )

    # Reference numbers (deduplicated, preserving order).
    ref_numbers: list[str] = []
    seen_refs: set[str] = set()
    raw_refs = order.get("refNumbers") if isinstance(order.get("refNumbers"), list) else []
    for raw_ref in (
        *raw_refs,
        order.get("secondaryRefNumber"),
        order.get("tertiaryRefNumber"),
        order.get("quaternaryRefNumber"),
        order.get("quinaryRefNumber"),
    ):
        cleaned = _clean_str(raw_ref)
        if cleaned and cleaned not in seen_refs:
            seen_refs.add(cleaned)
            ref_numbers.append(cleaned)

    # Service level: regular outbound/first shipment service -> order.service -> ediServiceLevelCode.
    service_level: str | None = None
    for s in (outbound_stops or stops):
        svc = s["shipment_fields"].get("service")
        if isinstance(svc, dict) and _clean_str(svc.get("name")):
            service_level = _clean_str(svc.get("name"))
            break
    if service_level is None:
        order_svc = order.get("service")
        if isinstance(order_svc, dict):
            service_level = _clean_str(order_svc.get("name"))
    if service_level is None:
        service_level = _clean_str(order.get("ediServiceLevelCode"))

    pieces, weight = _extract_pieces_and_weight(order, regular_shipments)

    return {
        "shipment_id": _clean_str(order.get("uuid")),
        "order_name": _clean_str(order.get("name")),
        "hawb": first_non_empty(
            _clean_str(sof.get("shipperBillOfLadingNumber")),
            _clean_str(sof.get("hawb")),
            _clean_str(sof.get("houseAirwayBillOfLadingNumber")),
        ),
        "mawb": _clean_str(sof.get("masterAirwayBillOfLadingNumber")),
        "po_number": _clean_str(sof.get("purchaseOrderNumber")),
        "reference_numbers": ref_numbers,
        "status": raw_status,
        "detailed_status": raw_detailed,
        "customer": customer_info,
        "carrier": carrier_info,
        "origin": _format_location(origin_addr),
        "destination": _format_location(dest_addr),
        "origin_address": _extract_address_dict(origin_addr),
        "destination_address": _extract_address_dict(dest_addr),
        "pickup_date": pickup_date,
        "delivery_date": delivery_date,
        "eta": eta,
        "created_at": _normalize_utc_datetime(order.get("createdAt")),
        "updated_at": _normalize_utc_datetime(order.get("updatedAt")),
        "pod_name": pod_name,
        "pod_datetime": pod_datetime,
        "equipment": _extract_equipment(order, stops),
        "driver": _extract_driver_name(order, stops),
        "pieces": pieces,
        "weight": weight,
        "service_level": service_level,
        "documents": _normalize_documents(documents),
    }


def _resolve_canonical_status(
    order: dict[str, Any],
    stops: list[dict[str, Any]],
    *,
    order_status_map: Mapping[str, str] | None,
    detailed_status_map: Mapping[str, str] | None,
) -> tuple[str, bool]:
    merged_order = {**DEFAULT_ORDER_STATUS_MAP, **{k.upper(): v for k, v in (order_status_map or {}).items()}}
    merged_detailed = {
        **DEFAULT_DETAILED_STATUS_MAP,
        **{k.upper(): v for k, v in (detailed_status_map or {}).items()},
    }

    raw_order_status = (_clean_str(order.get("status")) or "").upper()
    raw_detailed_v2 = (_clean_str(order.get("detailedStatusV2")) or "").upper()
    raw_detailed_text = _clean_str(order.get("detailedStatus"))

    canonical: str | None = None
    if raw_detailed_v2 and raw_detailed_v2 in merged_detailed:
        canonical = merged_detailed[raw_detailed_v2]
    elif raw_order_status and raw_order_status in merged_order:
        canonical = merged_order[raw_order_status]
    elif raw_detailed_text:
        canonical = status_from_text(raw_detailed_text, merged_detailed)
    elif raw_order_status:
        canonical = status_from_text(raw_order_status, merged_order)

    has_completed_delivery = any(
        s["stop_type"] == "DELIVERY" and (s["stop_status"] == "COMPLETED" or s["completed_at"] is not None)
        for s in stops
    )

    if canonical in (None, "UNKNOWN"):
        if has_completed_delivery:
            canonical = "DELIVERED"
        else:
            canonical = "UNKNOWN"

    is_cancelled = raw_order_status == "CANCELLED" or raw_detailed_v2 == "CANCELLED"
    delivered = (
        not is_cancelled
        and (
            canonical == "DELIVERED"
            or raw_order_status in _DELIVERED_ORDER_STATUSES
            or raw_detailed_v2 in _DELIVERED_DETAILED_STATUSES
            or has_completed_delivery
        )
    )
    return canonical, delivered


def _cap_event_code(code: str) -> str:
    cleaned = _WHITESPACE_RX.sub("_", str(code or "EVENT").strip()).upper()
    return (cleaned or "EVENT")[:50]


def _humanize_event_type(event_type: str) -> str:
    return event_type.replace("_", " ").strip().capitalize() or "Event"


def _build_tracking_events(
    order: dict[str, Any],
    stops: list[dict[str, Any]],
    default_timezone: str,
) -> list[TrackingEvent]:
    company = order.get("company") if isinstance(order.get("company"), dict) else {}
    order_tz = _clean_str(company.get("timeZone")) or default_timezone

    raw_events: list[tuple[int, TrackingEvent]] = []
    seq = 0

    def _add(event: TrackingEvent) -> None:
        nonlocal seq
        raw_events.append((seq, event))
        seq += 1

    # 1. Nested orderEvents (skip internal snapshot/notification noise).
    has_order_created_event = False
    order_events = order.get("orderEvents")
    if isinstance(order_events, list):
        for item in order_events:
            if not isinstance(item, dict):
                continue
            ev_type = (_clean_str(item.get("eventType")) or "").upper()
            if not ev_type:
                continue
            ts = _normalize_utc_datetime(item.get("createdAt"))
            if not ts:
                continue
            message = _clean_str(item.get("message"))
            if ev_type in _IGNORED_ORDER_EVENT_TYPES:
                continue
            if any(ev_type.endswith(suffix) for suffix in _IGNORED_ORDER_EVENT_SUFFIXES):
                continue
            if ev_type == "ORDER_UPDATED" and not message:
                continue

            if ev_type == "ORDER_CREATED":
                has_order_created_event = True

            desc = message or _humanize_event_type(ev_type)
            ev_status = status_from_text(f"{ev_type.replace('_', ' ')} {desc}", DEFAULT_DETAILED_STATUS_MAP)
            if ev_type == "ORDER_CREATED":
                ev_status = "BOOKED"
            elif ev_type == "STOP_COMPLETED":
                ev_status = "DELIVERED" if any(s["stop_type"] == "DELIVERY" for s in stops) else "IN_TRANSIT"

            _add(
                TrackingEvent(
                    timestamp=ts,
                    code=_cap_event_code(ev_type),
                    description=desc,
                    status=ev_status,
                )
            )

    # 2. Order-level milestone dates.
    created_at = _normalize_utc_datetime(order.get("createdAt"))
    if created_at and not has_order_created_event:
        _add(
            TrackingEvent(
                timestamp=created_at,
                code="ORDER_CREATED",
                description="Order created",
                status="BOOKED",
            )
        )

    received_origin = _normalize_utc_datetime(order.get("dateMarkedReceivedAtOrigin"))
    if received_origin:
        _add(
            TrackingEvent(
                timestamp=received_origin,
                code="RECEIVED_AT_ORIGIN",
                description="Received at origin",
                status="PICKED_UP",
            )
        )

    picked_date = _normalize_utc_datetime(order.get("pickedDate"))
    if picked_date:
        _add(
            TrackingEvent(
                timestamp=picked_date,
                code="PICKED_UP",
                description="Order picked up",
                status="PICKED_UP",
            )
        )

    on_hand_ts = first_non_empty(
        _normalize_utc_datetime(order.get("dateMarkedOnHand")),
        _normalize_utc_datetime(order.get("receivedDate")),
    )
    if on_hand_ts:
        _add(
            TrackingEvent(
                timestamp=on_hand_ts,
                code="ON_HAND",
                description="Freight marked on hand",
                status="IN_TRANSIT",
            )
        )

    loaded_ts = _normalize_utc_datetime(order.get("dateMarkedLoaded"))
    if loaded_ts:
        _add(
            TrackingEvent(
                timestamp=loaded_ts,
                code="LOADED",
                description="Freight loaded",
                status="IN_TRANSIT",
            )
        )

    refused_ts = _normalize_utc_datetime(order.get("refusedDate"))
    if refused_ts:
        reason = _clean_str(order.get("refusedReason"))
        desc = f"Refused: {reason}" if reason else "Order refused"
        _add(
            TrackingEvent(
                timestamp=refused_ts,
                code="REFUSED",
                description=desc,
                status="EXCEPTION",
            )
        )

    cancelled_ts = _normalize_utc_datetime(order.get("cancelled"))
    if cancelled_ts:
        _add(
            TrackingEvent(
                timestamp=cancelled_ts,
                code="CANCELLED",
                description="Order cancelled",
                status="EXCEPTION",
            )
        )

    # 3. Stop-level & regular shipment-level milestones (with real stop location/coords).
    seen_shipment_milestones: set[tuple[str, str]] = set()
    for s in stops:
        shipment = s["shipment"]
        ship_uuid = s["shipment_uuid"] or ""
        stop_type = s["stop_type"] or "STOP"
        addr = s["address"]
        city = _clean_str(addr.get("city")) if addr else None
        state = _clean_str(addr.get("state")) if addr else None
        location = s["location"]
        lat = addr.get("latitude") if addr else None
        lng = addr.get("longitude") if addr else None
        addr_name = _clean_str(addr.get("name")) if addr else None

        ofd_ts = _normalize_utc_datetime(shipment.get("dateMarkedOfd"))
        if ofd_ts and (ship_uuid, "OFD") not in seen_shipment_milestones:
            seen_shipment_milestones.add((ship_uuid, "OFD"))
            _add(
                TrackingEvent(
                    timestamp=ofd_ts,
                    code="OUT_FOR_DELIVERY",
                    description="Out for delivery",
                    status="OUT_FOR_DELIVERY",
                    location=location,
                    city=city,
                    state=state,
                    lat=lat,
                    long=lng,
                )
            )

        if s["arrived_at"]:
            label = stop_type.lower().replace("_", " ")
            desc = f"Arrived at {label} stop ({addr_name})" if addr_name else f"Arrived at {label} stop"
            _add(
                TrackingEvent(
                    timestamp=s["arrived_at"],
                    code=_cap_event_code(f"{stop_type}_ARRIVED"),
                    description=desc,
                    status="OUT_FOR_DELIVERY" if stop_type == "DELIVERY" else "IN_TRANSIT",
                    location=location,
                    city=city,
                    state=state,
                    lat=lat,
                    long=lng,
                )
            )

        if s["completed_at"]:
            signee = s["pod_signee"]
            if stop_type == "DELIVERY":
                code = "DELIVERED"
                desc = f"Delivered - Signed by {signee}" if signee else "Delivered"
                ev_status = "DELIVERED"
            elif stop_type in _INBOUND_STOP_TYPES:
                code = _cap_event_code(f"{stop_type}_COMPLETED")
                label = stop_type.replace("_", " ").title()
                desc = f"{label} completed - Signed by {signee}" if signee else f"{label} completed"
                ev_status = "PICKED_UP"
            else:
                code = _cap_event_code(f"{stop_type}_COMPLETED")
                label = stop_type.replace("_", " ").title()
                desc = f"{label} completed - Signed by {signee}" if signee else f"{label} completed"
                ev_status = "IN_TRANSIT"

            _add(
                TrackingEvent(
                    timestamp=s["completed_at"],
                    code=code,
                    description=desc,
                    status=ev_status,
                    location=location,
                    city=city,
                    state=state,
                    lat=lat,
                    long=lng,
                )
            )

        finalized_ts = _normalize_utc_datetime(shipment.get("dateMarkedFinalized"))
        if finalized_ts and (ship_uuid, "FINALIZED") not in seen_shipment_milestones:
            seen_shipment_milestones.add((ship_uuid, "FINALIZED"))
            _add(
                TrackingEvent(
                    timestamp=finalized_ts,
                    code="FINALIZED",
                    description="Shipment charges finalized",
                    status="DELIVERED",
                    location=location,
                    city=city,
                    state=state,
                    lat=lat,
                    long=lng,
                )
            )

    # Sort chronologically ascending, stable by original emission order, then deduplicate.
    raw_events.sort(key=lambda pair: (_time_sort_key(pair[1].timestamp), pair[0]))

    deduped: list[TrackingEvent] = []
    seen_keys: set[tuple[Any, ...]] = set()
    for _seq, ev in raw_events:
        identity = (
            ev.code,
            ev.timestamp,
            ev.city,
            ev.state,
            ev.description,
        )
        if identity in seen_keys:
            continue
        seen_keys.add(identity)
        deduped.append(ev)

    return deduped


def parse_trypallet_order(
    order_data: dict[str, Any],
    *,
    reference: str,
    carrier_code: str,
    bill_to: str = "",
    ref_type: str = "PRO",
    default_timezone: str = "America/New_York",
    order_status_map: Mapping[str, str] | None = None,
    detailed_status_map: Mapping[str, str] | None = None,
    eta_data: dict[str, Any] | None = None,
    documents: list[dict[str, Any]] | None = None,
) -> TrackingResult:
    """Parse a TryPallet order GraphQL payload into canonical ``TrackingResult``."""
    order = _unwrap_order(order_data)
    summary = extract_trypallet_summary(
        order,
        default_timezone=default_timezone,
        eta_data=eta_data,
        documents=documents,
    )
    stops = _collect_stops(order, default_timezone)
    canonical_status, delivered = _resolve_canonical_status(
        order,
        stops,
        order_status_map=order_status_map,
        detailed_status_map=detailed_status_map,
    )
    events = _build_tracking_events(order, stops, default_timezone)

    notes: list[str] = []
    if order.get("onHold") is True:
        notes.append("on_hold")
    if order.get("osd") is True:
        notes.append("osd")
    if order.get("hasDamage") is True:
        notes.append("has_damage")
    if order.get("hasShortage") is True:
        notes.append("has_shortage")
    if _clean_str(order.get("refusedReason")):
        notes.append(f"refused:{_clean_str(order.get('refusedReason'))}")
    if _clean_str(order.get("externalNotes")):
        notes.append(str(_clean_str(order.get("externalNotes"))))
    if _clean_str(order.get("notes")):
        notes.append(str(_clean_str(order.get("notes"))))

    resolved_reference = str(
        first_non_empty(summary["hawb"], reference, summary["order_name"]) or reference
    )
    raw_status = first_non_empty(summary["detailed_status"], summary["status"])

    return TrackingResult(
        reference=resolved_reference,
        ref_type=ref_type,
        carrier_code=carrier_code,
        bill_to=str(bill_to),
        status=canonical_status,
        raw_status=str(raw_status) if raw_status else None,
        delivered=delivered,
        pickup_date=summary["pickup_date"],
        delivery_date=summary["delivery_date"],
        eta=summary["eta"],
        origin=summary["origin"],
        destination=summary["destination"],
        pieces=summary["pieces"],
        weight=summary["weight"],
        service_level=summary["service_level"],
        pod_name=summary["pod_name"],
        pod_datetime=summary["pod_datetime"],
        events=events,
        raw=summary,
        notes=notes,
    )


def build_trypallet_activity(
    job: TrackingJob,
    result: TrackingResult | None,
    ctx: ActivityContext | None = None,
    *,
    status: str | None = None,
    ml_start: datetime | None = None,
    ml_end: datetime | None = None,
    error_message: str | None = None,
    ml_log: str | None = None,
    include_city_state: bool = True,
    pod_datetime_source_only: bool = True,
    preserve_event_offsets: bool = False,
) -> CarrierActivityPayload:
    """Build a validated 16-key TMS ``CarrierActivityPayload`` for any TryPallet carrier.

    Supports both the standard ``BaseCarrier`` calling form ``(job, result, ctx)`` and
    explicit keyword metadata ``(job, result, status=..., ml_start=..., ml_end=..., error_message=...)``.
    """
    if ctx is None:
        now = datetime.now(timezone.utc)
        start_dt = ml_start or now
        end_dt = ml_end or start_dt
        raw_outcome = (status or ("ok" if result is not None else "error")).strip().lower()
        scrape_outcome = _STATUS_TO_SCRAPE_OUTCOME.get(raw_outcome, SCRAPE_ERROR)
        ml_status = backend_ml_status(scrape_outcome)
        resolved_error = (error_message or "").strip()
        if ml_log is not None:
            resolved_log = ml_log
        elif result is not None and scrape_outcome == SCRAPE_OK:
            resolved_log = f"outcome={raw_outcome}; status={result.status}"
        elif resolved_error:
            resolved_log = f"outcome={raw_outcome}; {resolved_error}"
        else:
            resolved_log = f"outcome={raw_outcome}"
        ctx = ActivityContext(
            outcome=raw_outcome,
            ml_start=start_dt,
            ml_end=end_dt,
            ml_status=ml_status,
            ml_log=resolved_log,
            ml_error=resolved_error,
        )

    sanitized_result = result
    if result is not None and any(ev.timezone is not None for ev in result.events):
        sanitized_result = result.model_copy(
            update={
                "events": [
                    ev.model_copy(update={"timezone": None}) if ev.timezone is not None else ev
                    for ev in result.events
                ]
            }
        )

    return build_activity_payload(
        job,
        sanitized_result,
        ctx,
        preserve_event_offsets=preserve_event_offsets,
        pod_datetime_source_only=pod_datetime_source_only,
        include_city_state=include_city_state,
    )


__all__ = [
    "DEFAULT_DETAILED_STATUS_MAP",
    "DEFAULT_ORDER_STATUS_MAP",
    "build_trypallet_activity",
    "extract_trypallet_summary",
    "normalize_reference",
    "parse_trypallet_order",
    "select_matching_order",
]
