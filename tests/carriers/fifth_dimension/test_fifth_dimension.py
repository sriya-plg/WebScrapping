"""Unit tests for the self-contained 5th Dimension Logistix (e-Courier) carrier package."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

import httpx

from app.carriers.fifth_dimension import (
    FIFTH_DIMENSION_CONFIG,
    FifthDimensionCarrier,
    build_fifth_dimension_activity,
    parse_fifth_dimension_response,
)
from app.carriers.fifth_dimension.scraper import _resolve_tenant
from app.carriers.registry import carrier_registry
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext

START = datetime(2026, 12, 8, 14, 0, 0, tzinfo=timezone.utc)
END = datetime(2026, 12, 8, 14, 0, 2, tzinfo=timezone.utc)

SEARCH_ORDER_232603: dict[str, Any] = {
    "OrderID": "232603",
    "OrderNumber": "232603",
    "CustomerName": "PEGASUS LOGISTICS",
    "Dispatched": "11/17/2026 08:45:45 PM",
    "DueBy": "11/18/2026 05:53:17 PM",
    "ETA": "",
    "OrderAuth": "23703533",
    "OrderAlias": "439191",
    "InvoiceReference": "EWR - ORD",
    "OtherReference": "23703533",
    "IsDeleteOrder": "0",
    "LatestActivity": "Delivered on 11/18/2026 08:47 PM ET",
    "LatestDT": "11/18/2026 08:47:00 PM",
    "Stops": [
        {
            "Sequence": "1",
            "StopName": "PANASONIC HQ",
            "StopType": "P",
            "StopAddress": "Two Riverfront Plaza, Newark, NJ, 07102, USA",
            "Latitude": "40.736377",
            "Longitude": "-74.165007",
            "ScheduledDateTime": "11/18/2026 1:53:17 PM",
            "ScheduledDateTimeTZ": "ET",
        },
        {
            "Sequence": "2",
            "StopName": "PDG LINEHAUL | EWR-ORD",
            "StopType": "D",
            "StopAddress": "107 Trumbull St, Elizabeth, NJ, 07206, USA",
            "Latitude": "40.654983",
            "Longitude": "-74.176979",
            "ScheduledDateTime": "11/18/2026 5:53:17 PM",
            "ScheduledDateTimeTZ": "ET",
        },
    ],
    "Jobs": [{"RouteNumber": ""}],
}

DETAIL_ORDER_232603: dict[str, Any] = {
    "Order": {
        "@OrderID": "232603",
        "@OrderNumber": "232603",
        "@CustomerID": "155",
        "@SiteCode": "EWR",
        "@Auth": "23703533",
        "@OrderAlias": "439191",
        "@OtherReference": "23703533",
        "@InvoiceReference": "EWR - ORD",
        "@OrderStatus": "I",
        "@CreateDate": "11/16/2026 3:40:00 PM",
        "@OrderDate": "11/18/2026",
        "@DispatchDateTime": "11/17/2026 08:45:45 PM",
        "@PickedUpDateTime": "11/18/2026 12:41:40 PM",
        "@DeliveredDateTime": "11/18/2026 08:47:00 PM",
        "@PodName": "CHRISTOPHER DALE BENNETT",
        "@PodDateTime": "11/18/2026 08:47:00 PM",
        "@PodSign": "A" * 1024,
        "@Service": "PICKUP",
        "@Pieces": "1",
        "@Weight": "164",
        "@Description": "5th Cartage - JF",
        "OrderEvents": {
            "OrderEvent": [
                {
                    "@EventType": "PodSign at Delivery stop",
                    "@EventDateTime": "11/18/2026 01:51:00 PM",
                    "@Note": "Job: 1 Stop: 2 DS: 1",
                },
                {
                    "@EventType": "PodSign at Pickup stop",
                    "@EventDateTime": "11/18/2026 12:41:00 PM",
                    "@Note": "Job: 1 Stop: 1 DS: 1",
                },
                {
                    "@EventType": "OUT FOR DELIVERY",
                    "@EventDateTime": "11/18/2026 12:05:00 AM",
                    "@Note": "OFD-Out For Delivery",
                },
            ]
        },
    }
}


class _NoBrowserProvider:
    async def open_session(self, *args, **kwargs):
        raise AssertionError("FifthDimensionCarrier must not launch a browser session")

    async def close(self) -> None:
        return None


def _make_job(
    pro: str = "23703533",
    *,
    housebill: str = "HB-5THD-1",
    user_name: str | None = "pegasus_user",
    password: str | None = "super_secret",
    tracking_url: str = "https://portal.e-courier.com/?tenant=5dmlx",
) -> TrackingJob:
    cfg = CarrierConfig(
        id=55,
        carrierName="5th Dimension Logistix",
        carrierCode="5THD",
        trackingUrl=tracking_url,
        userName=user_name,
        password=password,
        billTo=134034,
        customerName="Pegasus Logistics",
        isActive=True,
    )
    return TrackingJob(
        carrier=cfg,
        shipment=ShipmentRef(housebill=housebill, proNumber=pro, vendorId="5THD"),
        search_by="proNumber",
        search_value=pro,
    )


def _ctx() -> ActivityContext:
    return ActivityContext(outcome="ok", ml_start=START, ml_end=END, ml_status=3, ml_log="ok")


def test_registry_resolves_5thd_and_aliases():
    for key in ("5THD", "5dmlx", "FIFTHDIMENSION", "5THDIMENSION", "GTIF"):
        assert carrier_registry.resolve_class(key) is FifthDimensionCarrier


def test_resolve_tenant_variants():
    assert _resolve_tenant("https://portal.e-courier.com/?tenant=5dmlx", "5dmlx") == "5dmlx"
    assert _resolve_tenant("https://portal.e-courier.com/?tenant=otherco", "5dmlx") == "otherco"
    assert (
        _resolve_tenant("https://portal.e-courier.com/tracking?tenantId=08Wky4FLBa6NwL8TxRa60", "5dmlx")
        == "5dmlx"
    )
    assert _resolve_tenant("https://5dmlx.e-courier.com/5dmlx/home", "fallback") == "5dmlx"
    assert _resolve_tenant(None, "5dmlx") == "5dmlx"


def test_track_batch_direct_api_multi_customer_found_and_not_found(tmp_path):
    calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode("utf-8"))
        headers = dict(request.headers)
        calls.append((path, body, headers))

        if path == "Login":
            assert body["website"] == "5dmlx"
            assert body["loginmode"] == "webremote"
            return httpx.Response(
                200,
                json={"status": "0", "UserGUID": "{TEST-GUID-1234}", "DefaultCustomerID": "100"},
            )
        if path == "GetCustomers":
            assert headers.get("userguid") == "{TEST-GUID-1234}"
            assert headers.get("customerid") == "100"
            return httpx.Response(
                200,
                json=[
                    {"CustomerID": "100", "CustomerCode": "PEG2001"},
                    {"CustomerID": "155", "CustomerCode": "PEG1001"},
                    {"CustomerID": "326", "CustomerCode": "PEG1002"},
                    {"CustomerID": "336", "CustomerCode": "PEG1003"},
                ],
            )
        if path == "SearchOrders":
            assert body["CustomerIDs"] == ["100", "155", "326", "336"]
            if body["Keyword"] == "23703533":
                return httpx.Response(200, json={"Total": "1", "Orders": [SEARCH_ORDER_232603]})
            return httpx.Response(200, json={"Total": "0", "Orders": []})
        if path == "GetJsonOrder":
            assert body == {"OrderID": "232603"}
            return httpx.Response(200, json=DETAIL_ORDER_232603)
        raise AssertionError(f"Unexpected endpoint: {path}")

    transport = httpx.MockTransport(handler)
    carrier = FifthDimensionCarrier(
        debug_dir=str(tmp_path),
        http_client_factory=lambda base_url, timeout: httpx.AsyncClient(
            base_url=base_url, timeout=timeout, transport=transport
        ),
    )
    carrier.definition = FIFTH_DIMENSION_CONFIG.model_copy(update={"inter_pro_delay_s": 0.0})

    jobs = [_make_job("23703533"), _make_job("99999999", housebill="HB-5THD-2")]
    result = asyncio.run(carrier.track_batch(_NoBrowserProvider(), jobs))

    assert result.missing == []
    assert result.errors == []
    assert result.outcomes["23703533"] == "found"
    assert result.outcomes["99999999"] == "not_found"
    # Base64 signature blob must be stripped before storage/logging.
    pod_sign = result.received["23703533"]["order"]["Order"]["@PodSign"]
    assert pod_sign.startswith("<omitted ")
    assert [c[0] for c in calls] == ["Login", "GetCustomers", "SearchOrders", "GetJsonOrder", "SearchOrders"]


def test_track_batch_falls_back_to_search_summary_when_detail_fails(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/", 1)[-1]
        if path == "Login":
            return httpx.Response(200, json={"status": "0", "UserGUID": "{GUID}", "DefaultCustomerID": "100"})
        if path == "GetCustomers":
            return httpx.Response(200, json=[{"CustomerID": "100"}, {"CustomerID": "155"}])
        if path == "SearchOrders":
            return httpx.Response(200, json={"Total": "1", "Orders": [SEARCH_ORDER_232603]})
        if path == "GetJsonOrder":
            return httpx.Response(500, text="server error")
        raise AssertionError(path)

    transport = httpx.MockTransport(handler)
    carrier = FifthDimensionCarrier(
        debug_dir=str(tmp_path),
        http_client_factory=lambda base_url, timeout: httpx.AsyncClient(
            base_url=base_url, timeout=timeout, transport=transport
        ),
    )
    carrier.definition = FIFTH_DIMENSION_CONFIG.model_copy(
        update={"inter_pro_delay_s": 0.0, "retry_attempts": 1}
    )

    job = _make_job("23703533")
    result = asyncio.run(carrier.track_batch(_NoBrowserProvider(), [job]))
    assert result.outcomes["23703533"] == "found"
    parsed = carrier.parse_response(result.received["23703533"], job)
    assert parsed.status == "DELIVERED"
    assert parsed.reference == "232603"
    assert parsed.origin == "Newark, NJ"
    assert parsed.destination == "Elizabeth, NJ"


def test_track_batch_missing_credentials_records_error(tmp_path):
    carrier = FifthDimensionCarrier(debug_dir=str(tmp_path))
    job = _make_job("23703533", user_name=None, password=None)
    result = asyncio.run(carrier.track_batch(_NoBrowserProvider(), [job]))

    assert result.outcomes["23703533"] == "error"
    assert result.missing == ["23703533"]
    assert "credentials" in (result.error_message or "").lower()


def test_parse_and_build_tms_activity_for_order_232603():
    job = _make_job("23703533")
    combined = {"search": SEARCH_ORDER_232603, "order": DETAIL_ORDER_232603}

    parsed = parse_fifth_dimension_response(combined, job)
    assert parsed.reference == "232603"
    assert parsed.status == "DELIVERED"
    assert parsed.pod_name == "CHRISTOPHER DALE BENNETT"
    assert parsed.pod_datetime == "2026-11-18T20:47:00"
    assert parsed.pickup_date == "2026-11-18T12:41:40"
    assert parsed.origin == "Newark, NJ"
    assert parsed.destination == "Elizabeth, NJ"
    assert parsed.pieces == 1
    assert parsed.weight == 164.0
    assert parsed.service_level == "PICKUP"
    assert len(parsed.events) >= 4
    assert parsed.events[0].code == "DELIVERED"
    assert parsed.events[0].city == "Elizabeth"
    assert parsed.events[0].state == "NJ"
    assert parsed.events[0].timezone == "ET"
    assert parsed.events[0].lat == 40.654983

    payload = build_fifth_dimension_activity(job, parsed, _ctx())
    wire = payload.to_wire_dict()
    assert wire["carrierCode"] == "5THD"
    assert wire["housebill"] == "HB-5THD-1"
    assert wire["proNumber"] == "23703533"
    assert wire["podName"] == "CHRISTOPHER DALE BENNETT"
    assert wire["podDateTime"] == "2026-11-18T20:47:00Z"
    assert wire["pieces"] == 1
    assert wire["events"][0]["code"] == "DELIVERED"
    assert wire["events"][0]["city"] == "Elizabeth"
    assert wire["events"][0]["state"] == "NJ"


def test_fifth_dimension_and_gtif_fetch_separate_shipments_and_preserve_tms_code(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.backend.client import ActivityPostResult
    from app.core.runner import Runner
    from app.settings import AppSettings

    configs = [
        CarrierConfig(
            id=55,
            carrierName="5th Dimension Logistix",
            carrierCode="5DMLX",
            trackingUrl="https://portal.e-courier.com/?tenant=5dmlx",
            userName="u1",
            password="p1",
            billTo=134034,
            customerName="Pegasus",
            isActive=True,
        ),
        CarrierConfig(
            id=56,
            carrierName="GTIF",
            carrierCode="GTIF",
            trackingUrl="https://portal.e-courier.com/?tenant=5dmlx",
            userName="u1",
            password="p1",
            billTo=134034,
            customerName="Pegasus",
            isActive=True,
        ),
    ]

    class MultiBackend:
        def __init__(self):
            self.shipment_queries: list[tuple[int, str]] = []
            self.posted: list[dict] = []

        async def get_carrier_configs(self):
            return configs

        async def get_shipments(self, bill_to, carrier_code):
            self.shipment_queries.append((bill_to, carrier_code))
            return [
                ShipmentRef(
                    housebill=f"HB-{carrier_code}",
                    proNumber="23703533" if carrier_code == "5DMLX" else "23709999",
                    vendorId=carrier_code,
                )
            ]

        async def add_carrier_activity(self, payload):
            self.posted.append(payload)
            return ActivityPostResult(ok=True, status_code=200, body={"isSuccess": True})

    def fake_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode("utf-8"))
        if path == "Login":
            return httpx.Response(200, json={"status": "0", "UserGUID": "{GUID}", "DefaultCustomerID": "100"})
        if path == "GetCustomers":
            return httpx.Response(200, json=[{"CustomerID": "100"}])
        if path == "SearchOrders":
            return httpx.Response(200, json={"Total": "1", "Orders": [{**SEARCH_ORDER_232603, "OrderAuth": body["Keyword"]}]})
        if path == "GetJsonOrder":
            return httpx.Response(200, json=DETAIL_ORDER_232603)
        raise AssertionError(path)

    monkeypatch.setattr(
        FifthDimensionCarrier,
        "_make_client",
        lambda self, base_url: httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(fake_handler)),
    )

    backend = MultiBackend()
    settings = AppSettings(
        logs_dir=str(tmp_path / "logs"),
        debug_dir=str(tmp_path / "debug"),
        browser_state_dir=str(tmp_path / "browser"),
    )
    runner = Runner(SimpleNamespace(settings=settings, backend=backend, queue=None, provider_factory=lambda *_: _NoBrowserProvider()), carrier_registry)

    result = asyncio.run(runner.run_once(force=True))
    # GetCarrierShipmentDetails was called separately for EACH carrier code.
    assert backend.shipment_queries == [(134034, "5DMLX"), (134034, "GTIF")]
    assert {(p["carrierCode"], p["proNumber"]) for p in backend.posted} == {
        ("5DMLX", "23703533"),
        ("GTIF", "23709999"),
    }
    assert "Pegasus/5DMLX" in result and "Pegasus/GTIF" in result

    # Filtering by --carrier GTIF runs only GTIF without touching 5DMLX.
    backend.shipment_queries.clear()
    backend.posted.clear()
    asyncio.run(runner.run_once(only={"GTIF"}, force=True))
    assert backend.shipment_queries == [(134034, "GTIF")]
    assert [p["carrierCode"] for p in backend.posted] == ["GTIF"]
