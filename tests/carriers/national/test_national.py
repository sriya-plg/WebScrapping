"""Unit tests for the self-contained National Delivery Systems carrier package."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

from app.browser.base import CapturedResponse
from app.carriers.national import (
    NATIONAL_CONFIG,
    NationalCarrier,
    build_national_activity,
    parse_national_response,
)
from app.carriers.registry import carrier_registry
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext, backend_ml_status
from tests.carriers.conftest import MockProvider, MockSession, make_jobs

FIXTURE = Path(__file__).parent / "fixtures" / "national_bill_details.json"
START = datetime(2026, 11, 30, 10, 13, 40, tzinfo=timezone.utc)
END = datetime(2026, 11, 30, 10, 13, 45, tzinfo=timezone.utc)


def _fast_national(tmp_path) -> NationalCarrier:
    carrier = NationalCarrier(debug_dir=str(tmp_path))
    carrier.definition = NATIONAL_CONFIG.model_copy(
        update={
            "landing_settle_s": 0.0,
            "pre_submit_delay_s": 0.0,
            "action_min_delay_s": 0.0,
            "action_max_delay_s": 0.0,
            "idle_window_s": 0.01,
            "return_to_tracking_after_submit": False,
        }
    )
    return carrier


def _national_job(housebill: str = "HB-NDS-1", bol: str = "139007859") -> TrackingJob:
    config = CarrierConfig(
        id=4,
        carrierName="National",
        carrierCode="NATIONA",
        trackingUrl="https://national-delivery.com/Track_Order",
        billTo=134034,
        customerName="Calix",
        isActive=True,
    )
    return TrackingJob(
        carrier=config,
        shipment=ShipmentRef(housebill=housebill, proNumber=bol, vendorId="NATIONA"),
        search_by="proNumber",
        search_value=bol,
    )


def test_registry_resolves_nationa_code():
    config = CarrierConfig(
        id=4,
        carrierName="National",
        carrierCode="NATIONA",
        trackingUrl="https://national-delivery.com/Track_Order",
        billTo=134034,
        isActive=True,
    )
    carrier = carrier_registry.create(config)
    assert isinstance(carrier, NationalCarrier)
    assert carrier.code == "NATIONA"
    assert carrier.tracking_url == "https://national-delivery.com/Track_Order"


def test_national_two_step_submit_and_bill_details_capture(tmp_path):
    fixture_raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    trace_url = (
        "https://ndsweb.tmwcloud.com/trace/bill_details_ajax.msw"
        "?search_value%5B%5D=ABC139007859&func=ExternalTrace"
    )
    options_url = "https://ndsweb.tmwcloud.com/trace/bill_details_ajax.msw?func=BillOptions"
    details_url = "https://ndsweb.tmwcloud.com/trace/bill_details_ajax.msw?func=BillDetails&dld=7539680"

    session = MockSession(
        {
            "ABC139007859": [
                CapturedResponse(trace_url, 200, {"DETAIL_LINE_ID": "7539680"}),
                CapturedResponse(options_url, 200, {"SHOW_STATUS_SECTION": "1"}),
                CapturedResponse(details_url, 200, fixture_raw),
            ]
        }
    )
    carrier = _fast_national(tmp_path)
    jobs = make_jobs(
        ["abc139007859"],
        carrier_code="NATIONA",
        tracking_url="https://national-delivery.com/Track_Order",
    )

    result = asyncio.run(carrier.track_batch(MockProvider(session), jobs))
    assert result.missing == []
    assert result.outcomes["abc139007859"] == "found"
    assert result.received["abc139007859"] == fixture_raw
    assert session.clicked_selectors == [
        (NATIONAL_CONFIG.submit_selector, False),
        (NATIONAL_CONFIG.second_submit_selector, False),
    ]
    assert session.inputs == ["ABC139007859"]


def test_national_no_results_records_not_found(tmp_path):
    trace_url = (
        "https://ndsweb.tmwcloud.com/trace/bill_details_ajax.msw"
        "?search_value%5B%5D=99999999999&func=ExternalTrace"
    )
    session = MockSession(
        {"99999999999": [CapturedResponse(trace_url, 200, {"NO_RESULTS": True})]}
    )
    carrier = _fast_national(tmp_path)
    job = _national_job(bol="99999999999")

    result = asyncio.run(carrier.track_batch(MockProvider(session), [job]))
    assert result.missing == []
    assert result.errors == []
    assert result.outcomes["99999999999"] == "not_found"
    assert result.received["99999999999"] == {"NO_RESULTS": True}

    parsed = carrier.parse_response(result.received["99999999999"], job)
    assert parsed.status == "UNKNOWN"
    assert parsed.delivered is False
    ctx = ActivityContext(
        outcome="not_found",
        ml_start=START,
        ml_end=END,
        ml_status=backend_ml_status("not_found"),
        ml_log="not found",
        ml_error="No Results found",
    )
    payload = carrier.build_activity_payload(job, parsed, ctx).to_wire_dict()
    assert payload["mlStatus"] == 4
    assert payload["podDateTime"] is None


def test_national_maps_bill_details_fixture_to_add_carrier_activity():
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    job = _national_job()

    result = parse_national_response(raw, job)
    assert result.reference == "139007859"
    assert result.carrier_code == "NATIONA"
    assert result.status == "DELIVERED"
    assert result.delivered is True
    assert result.origin == "COLUMBIA, MD"
    assert result.destination == "BOWIE, MD"
    assert result.pieces == 1
    assert result.weight == 310.0
    assert result.delivery_date == "2025-12-02T12:27:45"
    assert result.pod_datetime == "2025-12-02T12:27:45"
    assert len(result.events) == 1
    assert result.events[0].code == "OFDL"
    assert result.events[0].description == "OUT FOR DELIVERY"
    assert result.events[0].timestamp == "2025-12-02T07:55:00"

    ctx = ActivityContext(outcome="found", ml_start=START, ml_end=END, ml_status=3, ml_log="ok")
    payload = build_national_activity(job, result, ctx).to_wire_dict()
    assert payload["housebill"] == "HB-NDS-1"
    assert payload["proNumber"] == "139007859"
    assert payload["carrierCode"] == "NATIONA"
    assert payload["billTo"] == 134034
    assert payload["reference"] == "139007859"
    assert payload["pieces"] == 1
    assert payload["podDateTime"] == "2025-12-02T12:27:45Z"
    assert payload["events"] == [
        {
            "code": "OFDL",
            "description": "OUT FOR DELIVERY",
            "eventDateTime": "2025-12-02T07:55:00Z",
            "lat": 0,
            "long": 0,
        }
    ]


def test_national_in_transit_has_null_pod_datetime():
    raw = {
        "TLORDER": {
            "ACTUAL_DELIVERY": "",
            "BILL_NUMBER": "B1707358    ",
            "ORIGCITY": "COLUMBIA",
            "ORIGPROV": "MD",
            "DESTCITY": "BOWIE",
            "DESTPROV": "MD",
            "POD_SIGNED_BY": "",
        },
        "TLDTL": [{"PIECES": "2", "WEIGHT": "150.5"}],
        "ODRSTAT": [
            {
                "OS_STATUS_CODE": "OFDL",
                "S_SHORT_DESCRIPTION": "OUT FOR DELIVERY",
                "OS_CHANGED": "2025-12-02 07:55:00.000000",
                "OS_STAT_COMMENT": "Driver on route",
            }
        ],
        "TRACE": [{"TRACE_TYPE": "B", "TRACE_NUMBER": "139007859", "DESC": "Bill of Lading"}],
    }
    job = _national_job()
    result = parse_national_response(raw, job)
    assert result.status == "OUT_FOR_DELIVERY"
    assert result.delivered is False
    assert result.pod_datetime is None
    assert result.pieces == 2
    assert result.weight == 150.5
    assert result.events[0].description == "OUT FOR DELIVERY - Driver on route"

    ctx = ActivityContext(outcome="found", ml_start=START, ml_end=END, ml_status=3, ml_log="ok")
    payload = build_national_activity(job, result, ctx).to_wire_dict()
    assert payload["podDateTime"] is None
    assert payload["events"][0]["description"] == "OUT FOR DELIVERY - Driver on route"


def test_national_multiple_results_clicks_detail_link(tmp_path):
    fixture_raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    trace_url = "https://ndsweb.tmwcloud.com/trace/bill_details_ajax.msw?func=ExternalTrace"
    details_url = "https://ndsweb.tmwcloud.com/trace/bill_details_ajax.msw?func=BillDetails&dld=7539680"
    session = MockSession(
        {
            "139007859": [
                CapturedResponse(
                    trace_url,
                    200,
                    {"MULTIPLE_RESULTS": True, "traceResults": [{"DETAIL_LINE_ID": "7539680"}]},
                )
            ]
        },
        detail_responses_by_selector={
            'a[href*="displayExternalBill"]': [CapturedResponse(details_url, 200, fixture_raw)]
        },
    )
    carrier = _fast_national(tmp_path)
    result = asyncio.run(
        carrier.track_batch(MockProvider(session), [_national_job(bol="139007859")])
    )
    assert result.missing == []
    assert result.outcomes["139007859"] == "found"
    assert result.received["139007859"] == fixture_raw


def test_pw_session_capture_all_tracks_popup_pages():
    from types import SimpleNamespace
    from app.browser.playwright_provider import _PWSession

    class FakeEmitter:
        def __init__(self):
            self._handlers = {}

        def on(self, event, fn):
            self._handlers.setdefault(event, []).append(fn)

        def remove_listener(self, event, fn):
            if event in self._handlers and fn in self._handlers[event]:
                self._handlers[event].remove(fn)

        def emit(self, event, payload):
            for fn in list(self._handlers.get(event, [])):
                fn(payload)

    class FakePage(FakeEmitter):
        def __init__(self, url="https://national-delivery.com/Track_Order"):
            super().__init__()
            self.url = url

        def set_default_timeout(self, _ms):
            pass

    class FakeContext(FakeEmitter):
        def __init__(self, pages):
            super().__init__()
            self.pages = pages

    class FakeResponse:
        def __init__(self, url, status, body):
            self.url = url
            self.status = status
            self.headers = {"content-type": "application/json; charset=utf-8"}
            self.request = SimpleNamespace(resource_type="xhr")
            self._body = body

        async def json(self):
            return self._body

    main_page = FakePage()
    popup_page = FakePage("https://ndsweb.tmwcloud.com/trace/external_bill_viewer.msw")
    context = FakeContext([main_page])
    session = _PWSession(context, main_page, state_path=None, nav_timeout_s=10)

    async def run():
        async def trigger_popup():
            context.pages.append(popup_page)
            context.emit("page", popup_page)
            popup_page.emit(
                "response",
                FakeResponse(
                    "https://ndsweb.tmwcloud.com/trace/bill_details_ajax.msw?func=BillDetails&dld=7539680",
                    200,
                    {"TLORDER": {"BILL_NUMBER": "B1707358"}},
                ),
            )

        captured = await session.capture_all(
            trigger_popup,
            timeout_s=2.0,
            settle_s=0.01,
            until=lambda rs: any("func=BillDetails" in r.url for r in rs),
        )
        assert len(captured) == 1
        assert captured[0].json == {"TLORDER": {"BILL_NUMBER": "B1707358"}}
        assert not context._handlers.get("page")
        assert not main_page._handlers.get("response")
        assert not popup_page._handlers.get("response")

    asyncio.run(run())

