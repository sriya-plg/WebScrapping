"""Unit tests for the self-contained Forward Air carrier package."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from app.browser.base import CapturedResponse
from app.carriers.forward_air import (
    FORWARD_AIR_CONFIG,
    ForwardAirCarrier,
    build_forward_air_activity,
    parse_forward_air_response,
)
from app.carriers.shared import parsing
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext
from tests.carriers.conftest import MockProvider, MockSession, make_jobs

START = datetime(2026, 10, 11, 7, 22, 20, tzinfo=timezone.utc)
END = datetime(2026, 10, 11, 7, 22, 25, tzinfo=timezone.utc)


def _fast_forward_air(tmp_path) -> ForwardAirCarrier:
    carrier = ForwardAirCarrier(debug_dir=str(tmp_path))
    carrier.definition = FORWARD_AIR_CONFIG.model_copy(
        update={
            "landing_settle_s": 0.0,
            "pre_submit_delay_s": 0.0,
            "inter_pro_delay_s": 0.0,
            "action_min_delay_s": 0.0,
            "action_max_delay_s": 0.0,
            "idle_window_s": 0.01,
            "return_to_tracking_after_submit": False,
        }
    )
    return carrier


def _forwardair_job(housebill: str = "23600001", pro: str = "96765557") -> TrackingJob:
    config = CarrierConfig(
        id=1,
        carrierName="Forward Air",
        carrierCode="FORW-LTL",
        trackingUrl="https://www.forwardair.com/tracking",
        billTo=134034,
        customerName="Calix",
        isActive=True,
    )
    return TrackingJob(
        carrier=config,
        shipment=ShipmentRef(housebill=housebill, proNumber=pro, vendorId="FORW-LTL"),
        search_by="proNumber",
        search_value=pro,
    )


def test_forward_air_tag_input_force_click_and_results_batch(tmp_path):
    url = "https://api-prod.forwardair.com/tracking/shipments"
    payload = {
        "results": [
            {"AirbillNumber": "96765557", "CurrentStatusDescription": "Delivered"},
            {"AirbillNumber": "96765558", "CurrentStatusDescription": "In Transit"},
        ]
    }
    session = MockSession({"96765557,96765558": [CapturedResponse(url, 200, payload)]})
    carrier = _fast_forward_air(tmp_path)
    jobs = make_jobs(["96765557", "96765558"], carrier_code="FORW-LTL")

    result = asyncio.run(carrier.track_batch(MockProvider(session), jobs))
    assert result.missing == []
    assert session.presses == ["Enter", "Enter"]
    assert any(force is True for _sel, force in session.clicked_selectors)
    assert result.outcomes["96765557"] == "found"
    assert result.outcomes["96765558"] == "found"


def test_forward_air_maps_pod_and_status_rows():
    raw = {
        "CurrentStatusDescription": "Invoiced",
        "PodSignedBy": "Jamie Chisholm",
        "AirbillNumber": "96765557",
        "PodDate": "07/31/2026 10:55",
        "Origin": "DFW",
        "Destination": "MEM",
        "Pieces": 5,
        "Weight": 2127,
        "Statuses": [
            {
                "statusCode": "INVC",
                "RecordDate": "07/14/2026 11:25",
                "StatusDescription": "Invoiced",
                "AirportCode": "GCY",
                "TimeZoneCode": "ET",
            },
            {
                "statusCode": "DLV",
                "RecordDate": "07/31/2026 10:55",
                "StatusDescription": "Delivered",
                "AirportCode": "MEM",
                "TimeZoneCode": "CT",
            },
            {
                "statusCode": "PUP",
                "RecordDate": "07/17/2026 23:13",
                "StatusDescription": "Picked Up",
                "AirportCode": "DFW",
                "TimeZoneCode": "CT",
            },
        ],
    }
    job = _forwardair_job()
    result = parse_forward_air_response(raw, job)
    assert result.reference == "96765557"
    assert result.pod_name == "Jamie Chisholm"
    assert result.pod_datetime == "2026-07-31T10:55:00"
    assert [(e.code, e.description, e.timezone) for e in result.events] == [
        ("INVC", "Invoiced", "ET"),
        ("DLV", "Delivered", "CT"),
        ("PUP", "Picked Up", "CT"),
    ]

    ctx = ActivityContext(outcome="found", ml_start=START, ml_end=END, ml_status=3, ml_log="ok")
    payload = build_forward_air_activity(job, result, ctx).to_wire_dict()
    assert payload["housebill"] == "23600001"
    assert payload["proNumber"] == "96765557"
    assert payload["reference"] == "96765557"
    assert payload["podName"] == "Jamie Chisholm"
    assert payload["podDateTime"] == "2026-07-31T10:55:00"
    assert payload["events"][0]["code"] == "INVC"
    assert payload["events"][0]["airportCode"] == "GCY"
    assert payload["events"][0]["timezone"] == "ET"
    assert payload["events"][0]["eventDateTime"] == "2026-07-14T11:25:00"
    assert payload["events"][1]["code"] == "DLV"
    assert payload["events"][1]["eventDateTime"] == "2026-07-31T10:55:00"
    assert payload["events"][2]["eventDateTime"] == "2026-07-17T23:13:00"
    assert "city" not in payload["events"][0]


def test_us_timezone_fallback_without_system_tzdata(monkeypatch):
    def _missing(name):
        raise parsing.ZoneInfoNotFoundError(name)

    monkeypatch.setattr(parsing, "ZoneInfo", _missing)
    assert parsing.apply_us_zone_abbrev("2026-07-31T10:55:00", "CT") == "2026-07-31T10:55:00-05:00"
    assert parsing.apply_us_zone_abbrev("2026-08-03T10:51:00", "ET") == "2026-08-03T10:51:00-04:00"
    assert parsing.apply_us_zone_abbrev("2026-01-15T09:00:00", "CT") == "2026-01-15T09:00:00-06:00"
    assert parsing.apply_us_zone_abbrev("2026-03-08T01:59:00", "ET") == "2026-03-08T01:59:00-05:00"
    assert parsing.apply_us_zone_abbrev("2026-03-08T02:00:00", "ET") == "2026-03-08T02:00:00-04:00"
    assert parsing.apply_us_zone_abbrev("2026-11-01T01:59:00", "PT") == "2026-11-01T01:59:00-07:00"
    assert parsing.apply_us_zone_abbrev("2026-11-01T02:00:00", "PT") == "2026-11-01T02:00:00-08:00"
