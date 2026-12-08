"""Unit tests for the self-contained Estes carrier package."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.browser.base import CapturedResponse
from app.carriers.estes import ESTES_CONFIG, EstesCarrier, build_estes_activity, parse_estes_response
from app.carriers.shared.parsing import get_path, strip_time_offset
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext, backend_datetime
from tests.carriers.conftest import MockProvider, MockSession, make_jobs

FIXTURE = Path(__file__).parent / "fixtures" / "estes_response.json"
START = datetime(2026, 10, 11, 7, 22, 20, tzinfo=timezone.utc)
END = datetime(2026, 10, 11, 7, 22, 25, tzinfo=timezone.utc)


def _fast_estes(tmp_path, *, batch_size: int = 2, retry_missing: bool = True) -> EstesCarrier:
    carrier = EstesCarrier(debug_dir=str(tmp_path))
    carrier.definition = ESTES_CONFIG.model_copy(
        update={
            "batch_size": batch_size,
            "landing_settle_s": 0.0,
            "pre_submit_delay_s": 0.0,
            "inter_batch_delay_s": 0.0,
            "action_min_delay_s": 0.0,
            "action_max_delay_s": 0.0,
            "idle_window_s": 0.01,
            "retry_missing_individually": retry_missing,
        }
    )
    return carrier


def _estes_job(housebill: str = "23671345", pro: str = "184-8684463") -> TrackingJob:
    config = CarrierConfig(
        id=1,
        carrierName="Estes",
        carrierCode="ESTE03",
        trackingUrl="https://www.estes-express.com/myestes/shipment-tracking/",
        billTo=134034,
        customerName="Calix",
        isActive=True,
    )
    return TrackingJob(
        carrier=config,
        shipment=ShipmentRef(housebill=housebill, proNumber=pro, vendorId="ESTE03"),
        search_by="proNumber",
        search_value=pro,
    )


def _ctx(ml_start: datetime = START, ml_end: datetime = END) -> ActivityContext:
    return ActivityContext(outcome="found", ml_start=ml_start, ml_end=ml_end, ml_status=3, ml_log="ok")


def test_estes_chunk_boundaries_and_per_pro_capture(tmp_path):
    url = "https://myestes-api.estes-express.com/shipmenttracking/history"
    responses = {
        "1111111111\n2222222222": [
            CapturedResponse(url, 200, {"data": [{"pro": "1111111111", "status": {"conciseStatus": "In Transit"}}]}),
            CapturedResponse(url, 200, {"data": [{"pro": "2222222222", "status": {"conciseStatus": "Delivered"}}]}),
        ],
        "3333333333": [
            CapturedResponse(url, 200, {"data": [{"pro": "3333333333", "status": {"conciseStatus": "Picked Up"}}]}),
        ],
    }
    session = MockSession(responses)
    carrier = _fast_estes(tmp_path, batch_size=2)
    jobs = make_jobs(["111-1111111", "222-2222222", "333-3333333"], carrier_code="ESTE03")

    result = asyncio.run(carrier.track_batch(MockProvider(session), jobs))
    assert session.clicks == 2
    assert result.missing == []
    assert len(result.received) == 3
    assert session.typed_chunks == []


def test_estes_not_found_code_50010_and_query_param_correlation(tmp_path):
    url = "https://myestes-api.estes-express.com/shipmenttracking/history?pro=1848508033"
    body = {"data": [], "error": {"code": 50010, "message": "Not found.", "details": ""}}
    session = MockSession({"1848508033": [CapturedResponse(url, 200, body)]})
    carrier = _fast_estes(tmp_path, batch_size=1, retry_missing=False)

    outcome, summary = carrier.classify_raw(body)
    assert outcome == "not_found"
    assert summary["error_message"] == "Not found."
    assert summary["data_count"] == 0

    result = asyncio.run(carrier.track_batch(MockProvider(session), [_estes_job(pro="184-8508033")]))
    assert result.missing == []
    assert result.outcomes["184-8508033"] == "not_found"
    assert result.received["184-8508033"] == body


def test_estes_missing_pro_retried_individually_and_chunk_failure_recovers(tmp_path):
    url = "https://myestes-api.estes-express.com/shipmenttracking/history"
    responses = {
        "1111111111\n2222222222": [
            CapturedResponse(url, 200, {"data": [{"pro": "1111111111", "status": {"conciseStatus": "In Transit"}}]})
        ],
        "2222222222": [
            CapturedResponse(url, 200, {"data": [{"pro": "2222222222", "status": {"conciseStatus": "Delivered"}}]})
        ],
    }
    session = MockSession(responses)
    carrier = _fast_estes(tmp_path, batch_size=2, retry_missing=True)
    jobs = make_jobs(["1111111111", "2222222222"], carrier_code="ESTE03")

    result = asyncio.run(carrier.track_batch(MockProvider(session), jobs))
    assert result.missing == []
    assert session.inputs == ["1111111111\n2222222222", "2222222222"]


def test_estes_legacy_fixture_maps_events():
    raw = json.loads(FIXTURE.read_text())
    result = parse_estes_response(raw, _estes_job(pro="1234567890"))
    assert result.status == "DELIVERED"
    assert result.events[0].description == "Delivered"


def test_estes_movement_history_maps_to_add_carrier_activity():
    raw = {
        "data": [{
            "pro": "1848718241",
            "deliveryDate": "2026-10-07",
            "deliveryTime": "13:01:59-05:00",
            "receivedBy": "Seth",
            "driverInfo": {"name": " Andrew"},
            "status": {"conciseStatus": "Delivered", "expandedStatus": "Delivery Completed - OK"},
            "originTerminal": {"geoCoordinates": ["-97.3410885", "32.837842"]},
            "destinationTerminal": {"geoCoordinates": ["-96.713927", "43.59406"]},
            "movementHistory": [
                {
                    "id": "Pickup",
                    "description": "Actual Pickup",
                    "transportEventTypeCode": "Actual Pickup",
                    "statusHistory": [{
                        "expandedStatus": "Pickup Location Serviced",
                        "referenceDate": "2026-10-02",
                        "referenceTime": "19:33:51-05:00",
                    }],
                },
                {
                    "id": "164",
                    "description": "Planned Waypoint",
                    "transportEventTypeCode": "Planned Waypoint",
                    "location": {
                        "name": "Kansas City",
                        "geoCoordinates": ["-94.670554", "39.089552"],
                    },
                    "statusHistory": [
                        {
                            "expandedStatus": "En route to Estes facility at Kansas City, KS (164)",
                            "referenceDate": "2026-10-06",
                            "referenceTime": "02:44:48-05:00",
                        },
                        {
                            "expandedStatus": "Departed Estes facility at Kansas City, KS (164)",
                            "referenceDate": "2026-10-06",
                            "referenceTime": "21:37:45-05:00",
                        },
                    ],
                },
                {
                    "id": "Delivery",
                    "description": "Actual Delivery",
                    "transportEventTypeCode": "Delivery",
                    "statusHistory": [
                        {
                            "expandedStatus": "Out for Delivery",
                            "referenceDate": "2026-10-07",
                            "referenceTime": "10:22:44-05:00",
                        },
                        {
                            "expandedStatus": "Delivery Completed - OK",
                            "referenceDate": "2026-10-07",
                            "referenceTime": "13:01:59-05:00",
                        },
                    ],
                },
            ],
        }],
    }
    job = _estes_job()
    result = parse_estes_response(raw, job)
    assert result.reference == "1848718241"
    assert result.pod_name == "Seth"
    assert result.pod_datetime.startswith("2026-10-07T13:01:59")
    assert [e.description for e in result.events] == [
        "Pickup Location Serviced",
        "Actual Pickup",
        "En route to Estes facility at Kansas City, KS (164)",
        "Departed Estes facility at Kansas City, KS (164)",
        "Planned Waypoint",
        "Out for Delivery",
        "Delivery Completed - OK",
        "Actual Delivery",
    ]
    assert result.events[0].code == "Pickup Location Serviced"
    assert result.events[0].timezone is None
    assert result.events[0].lat == pytest.approx(32.837842)
    assert result.events[0].long == pytest.approx(-97.3410885)
    assert result.events[2].timestamp == "2026-10-06T02:44:48-05:00"
    assert result.events[3].timestamp == "2026-10-06T21:37:45-05:00"
    assert result.events[2].lat == pytest.approx(39.089552)
    assert result.events[2].long == pytest.approx(-94.670554)
    assert result.events[4].code == "Planned Waypoint"
    assert result.events[-1].code == "Delivery"
    assert result.events[-1].lat == pytest.approx(43.59406)
    assert result.events[-1].long == pytest.approx(-96.713927)

    payload = build_estes_activity(job, result, _ctx()).to_wire_dict()
    assert payload["proNumber"] == "184-8684463"
    assert payload["carrierCode"] == "ESTE03"
    assert payload["reference"] == "1848718241"
    assert payload["podName"] == "Seth"
    assert payload["podDateTime"] == "2026-10-07T13:01:59Z"
    assert [ev["code"] for ev in payload["events"]] == [
        "Pickup Location Serviced",
        "Actual Pickup",
        "En route to Estes facility at Kansas City, KS (164",
        "Departed Estes facility at Kansas City, KS (164)",
        "Planned Waypoint",
        "Out for Delivery",
        "Delivery Completed - OK",
        "Delivery",
    ]
    assert all(len(ev["code"]) <= 50 for ev in payload["events"])
    assert payload["events"][2]["eventDateTime"] == "2026-10-06T02:44:48-05:00"
    assert "timezone" not in payload["events"][2]
    assert payload["events"][3]["eventDateTime"] == "2026-10-06T21:37:45-05:00"
    assert payload["events"][-1]["eventDateTime"] == "2026-10-07T13:01:59-05:00"


def test_estes_status_history_dedupes_and_preserves_offsets():
    raw = {
        "data": [{
            "pro": "1848683493",
            "deliveryDate": "2026-09-09",
            "deliveryTime": "09:50:59-06:00",
            "movementHistory": [
                {
                    "id": "225",
                    "description": "Planned Waypoint",
                    "transportEventTypeCode": "Planned Waypoint",
                    "location": {
                        "address": {"city": "Salt Lake City", "state": "UT"},
                        "geoCoordinates": ["-111.967766", "40.742635"],
                    },
                    "statusHistory": [
                        {"conciseStatus": "In Transit", "expandedStatus": "Arrived at facility",
                         "referenceDate": "2026-09-04", "referenceTime": "13:46:52-06:00"},
                        {"conciseStatus": "In Transit", "expandedStatus": "Arrived at facility",
                         "referenceDate": "2026-09-04", "referenceTime": "13:46:52-06:00"},
                        {"conciseStatus": "In Transit", "expandedStatus": "Departed facility",
                         "referenceDate": "2026-09-09", "referenceTime": "01:21:50-06:00"},
                    ],
                },
                {
                    "id": "Delivery",
                    "description": "Actual Delivery",
                    "transportEventTypeCode": "Delivery",
                    "statusHistory": [
                        {"conciseStatus": "Delivered", "expandedStatus": "Delivery Completed - OK",
                         "referenceDate": "2026-09-09", "referenceTime": "09:50:59-06:00"},
                    ],
                },
            ],
        }],
    }
    job = _estes_job(pro="1848683493")
    result = parse_estes_response(raw, job)
    assert len(result.events) == 5
    assert result.events[0].city == "Salt Lake City"
    assert result.events[0].state == "UT"
    assert result.events[0].timestamp == "2026-09-04T13:46:52-06:00"
    assert result.events[0].timezone is None
    assert result.events[3].city is None
    assert result.events[3].lat is None

    payload = build_estes_activity(job, result, _ctx()).to_wire_dict()
    assert payload["events"][0]["eventDateTime"] == "2026-09-04T13:46:52-06:00"
    assert "timezone" not in payload["events"][0]
    assert payload["events"][0]["city"] == "Salt Lake City"
    assert payload["events"][0]["state"] == "UT"
    assert payload["events"][3]["lat"] == 0
    assert payload["events"][3]["long"] == 0


def test_estes_pod_datetime_edge_cases():
    job = _estes_job(housebill="23696250", pro="184-8730267")
    ml_start = datetime(2026, 11, 12, 11, 50, 0, tzinfo=timezone.utc)
    ml_end = datetime(2026, 11, 12, 11, 58, 12, tzinfo=timezone.utc)

    # 1. Pickup-only has no podDateTime and preserves mlStart/mlEnd.
    raw_pickup = {
        "data": [{
            "pro": "1848730267",
            "pickupDate": "2026-11-02",
            "pickupTime": "12:20:51-06:00",
            "status": {"conciseStatus": "Departed Pickup Location"},
        }]
    }
    res_pickup = parse_estes_response(raw_pickup, job)
    payload_pickup = build_estes_activity(job, res_pickup, _ctx(ml_start, ml_end)).to_wire_dict()
    assert res_pickup.pod_datetime is None
    assert payload_pickup["podDateTime"] is None
    assert payload_pickup["mlStartDateTime"] == "2026-11-12T11:50:00Z"
    assert payload_pickup["mlEndDateTime"] == "2026-11-12T11:58:12Z"

    # 2. deliveryDate + deliveryTime populate podDateTime.
    raw_del = {
        "data": [{
            "pro": "1848730267",
            "deliveryDate": "2026-11-04",
            "deliveryTime": "09:15:30",
            "status": {"expandedStatus": "Delivery Completed - OK"},
        }]
    }
    res_del = parse_estes_response(raw_del, job)
    payload_del = build_estes_activity(job, res_del, _ctx()).to_wire_dict()
    assert res_del.pod_datetime == "2026-11-04T09:15:30"
    assert payload_del["podDateTime"] == "2026-11-04T09:15:30Z"

    # 3. deliveryDate without deliveryTime is NOT a POD timestamp.
    raw_date_only = {"data": [{"pro": "1848730267", "deliveryDate": "2026-11-04"}]}
    res_date_only = parse_estes_response(raw_date_only, job)
    payload_date_only = build_estes_activity(job, res_date_only, _ctx()).to_wire_dict()
    assert res_date_only.pod_datetime is None
    assert payload_date_only["podDateTime"] is None

    # 4. Explicit source podDateTime wins over composed deliveryDate+deliveryTime.
    raw_explicit = {
        "data": [{
            "pro": "1848730267",
            "podDateTime": "2026-11-04T08:30:00-06:00",
            "deliveryDate": "2026-11-05",
            "deliveryTime": "09:15:30-06:00",
        }]
    }
    res_explicit = parse_estes_response(raw_explicit, job)
    payload_explicit = build_estes_activity(job, res_explicit, _ctx()).to_wire_dict()
    assert res_explicit.pod_datetime == "2026-11-04T08:30:00-06:00"
    assert payload_explicit["podDateTime"] == "2026-11-04T14:30:00Z"

    # 5. Delivered status without POD timestamp must not infer scrape or event time.
    raw_delivered_no_pod = {
        "data": [{
            "pro": "1848730267",
            "status": {"expandedStatus": "Delivery Completed - OK"},
            "movementHistory": [{
                "id": "Pickup",
                "description": "Actual Pickup",
                "statusHistory": [{
                    "expandedStatus": "Pickup Location Serviced",
                    "referenceDate": "2026-11-02",
                    "referenceTime": "12:20:51-06:00",
                }],
            }],
        }]
    }
    res_no_pod = parse_estes_response(raw_delivered_no_pod, job)
    payload_no_pod = build_estes_activity(job, res_no_pod, _ctx()).to_wire_dict()
    assert res_no_pod.delivered
    assert res_no_pod.pod_datetime is None
    assert payload_no_pod["podDateTime"] is None


def test_time_offset_stripped_without_conversion():
    assert strip_time_offset("15:18:00-05:00") == "15:18:00"
    assert strip_time_offset("15:18:00+05:00") == "15:18:00"
    assert strip_time_offset("15:18:00-0500") == "15:18:00"
    assert strip_time_offset("15:18:00.123-05:00") == "15:18:00.123"
    assert strip_time_offset("15:18-05:00") == "15:18"
    assert strip_time_offset("15:18:00") == "15:18:00"
    assert strip_time_offset(None) is None

    obj = {"deliveryTime": "15:18:00-05:00", "deliveryDate": "2026-10-07"}
    assert get_path(obj, "deliveryTime") == "15:18:00"
    assert backend_datetime("15:18:00-05:00", fallback=datetime(2026, 10, 7, tzinfo=timezone.utc)) == "2026-10-07T15:18:00Z"
    assert backend_datetime("2026-10-07T15:18:00") == "2026-10-07T15:18:00Z"
