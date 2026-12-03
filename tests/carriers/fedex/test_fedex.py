"""Unit tests for the self-contained FedEx carrier package."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

from app.browser.base import CapturedResponse
from app.carriers.fedex import (
    FEDEX_CONFIG,
    FedExCarrier,
    build_fedex_activity,
    parse_fedex_response,
)
from app.carriers.registry import carrier_registry
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext, backend_ml_status
from tests.carriers.conftest import MockProvider, MockSession, make_jobs

FIXTURE = Path(__file__).parent / "fixtures" / "fedex_shipments_response.json"
START = datetime(2026, 12, 2, 10, 43, 10, tzinfo=timezone.utc)
END = datetime(2026, 12, 2, 10, 43, 18, tzinfo=timezone.utc)


def _fast_fedex(tmp_path) -> FedExCarrier:
    carrier = FedExCarrier(debug_dir=str(tmp_path))
    carrier.definition = FEDEX_CONFIG.model_copy(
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


def _fedex_job(housebill: str = "HB-FDX-1", pro: str = "880002618011") -> TrackingJob:
    config = CarrierConfig(
        id=5,
        carrierName="FedEx",
        carrierCode="FEDEX",
        trackingUrl="https://www.fedex.com/en-in/home.html",
        billTo=134034,
        customerName="Calix",
        isActive=True,
    )
    return TrackingJob(
        carrier=config,
        shipment=ShipmentRef(housebill=housebill, proNumber=pro, vendorId="FEDEX"),
        search_by="proNumber",
        search_value=pro,
    )


def test_registry_resolves_fedex_code():
    config = CarrierConfig(
        id=5,
        carrierName="FedEx",
        carrierCode="FEDEX",
        trackingUrl="https://www.fedex.com/en-in/home.html",
        billTo=134034,
        isActive=True,
    )
    carrier = carrier_registry.create(config)
    assert isinstance(carrier, FedExCarrier)
    assert carrier.code == "FEDEX"
    assert carrier.tracking_url == "https://www.fedex.com/en-in/home.html"


def test_fedex_scrape_captures_shipments_api_response(tmp_path):
    fixture_raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    url = "https://api.fedex.com/track/v2/shipments"
    session = MockSession(
        {
            "880002618011": [
                CapturedResponse("https://www.fedex.com/wtrk/track/assets/locale/en.json", 200, {"ok": True}),
                CapturedResponse(url, 200, fixture_raw),
            ]
        }
    )
    carrier = _fast_fedex(tmp_path)
    jobs = make_jobs(
        ["8800-0261-8011"],
        carrier_code="FEDEX",
        tracking_url="https://www.fedex.com/en-in/home.html",
    )

    result = asyncio.run(carrier.track_batch(MockProvider(session), jobs))
    assert result.missing == []
    assert result.outcomes["8800-0261-8011"] == "found"
    assert result.received["8800-0261-8011"]["trackingNbr"] == "880002618011"
    assert session.inputs == ["880002618011"]
    assert session.clicked_selectors == [(FEDEX_CONFIG.submit_selector, False)]


def test_fedex_not_found_variants_recorded_as_not_found(tmp_path):
    url = "https://api.fedex.com/track/v2/shipments"
    not_found_payload = {
        "output": {
            "packages": [
                {
                    "trackingNbr": "999999999999",
                    "notFound": True,
                    "successful": False,
                    "trackErrCD": "TRACKING.TRACKINGNUMBER.NOTFOUND",
                    "error": {
                        "code": "TRACKING.TRACKINGNUMBER.NOTFOUND",
                        "message": "Tracking number cannot be found.",
                    },
                }
            ]
        }
    }
    session = MockSession({"999999999999": [CapturedResponse(url, 200, not_found_payload)]})
    carrier = _fast_fedex(tmp_path)
    job = _fedex_job(pro="999999999999")

    result = asyncio.run(carrier.track_batch(MockProvider(session), [job]))
    assert result.missing == []
    assert result.errors == []
    assert result.outcomes["999999999999"] == "not_found"
    assert result.summaries["999999999999"]["error_code"] == "TRACKING.TRACKINGNUMBER.NOTFOUND"

    parsed = carrier.parse_response(result.received["999999999999"], job)
    assert parsed.status == "UNKNOWN"
    assert parsed.delivered is False
    ctx = ActivityContext(
        outcome="not_found",
        ml_start=START,
        ml_end=END,
        ml_status=backend_ml_status("not_found"),
        ml_log="not found",
        ml_error="Tracking number cannot be found.",
    )
    payload = carrier.build_activity_payload(job, parsed, ctx).to_wire_dict()
    assert payload["mlStatus"] == 4
    assert payload["podDateTime"] is None


def test_fedex_maps_shipments_fixture_to_add_carrier_activity():
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    job = _fedex_job()

    result = parse_fedex_response(raw, job)
    assert result.reference == "880002618011"
    assert result.carrier_code == "FEDEX"
    assert result.status == "DELIVERED"
    assert result.delivered is True
    assert result.service_level == "FedEx Ground"
    assert result.origin == "MILPITAS, CA"
    assert result.destination == "PAULSBORO, NJ"
    assert result.pieces == 1
    assert result.weight == 3.0
    assert result.pod_name == "CHALLIGAN"
    assert result.pod_datetime == "2026-11-23T09:42:47-05:00"
    assert len(result.events) == 18

    latest = result.events[0]
    assert latest.code == "DL"
    assert latest.description == "Delivered"
    assert latest.city == "Paulsboro"
    assert latest.state == "NJ"
    assert latest.timezone is None
    assert latest.timestamp == "2026-11-23T09:42:47"

    possession = result.events[16]
    assert possession.code == "IP"
    assert possession.description == "In FedEx possession - At FedEx location"
    assert possession.city == "FREMONT"
    assert possession.state == "CA"
    assert possession.timezone is None
    assert possession.timestamp == "2026-11-16T14:00:00"

    ctx = ActivityContext(outcome="found", ml_start=START, ml_end=END, ml_status=3, ml_log="ok")
    payload = build_fedex_activity(job, result, ctx).to_wire_dict()
    assert payload["housebill"] == "HB-FDX-1"
    assert payload["proNumber"] == "880002618011"
    assert payload["carrierCode"] == "FEDEX"
    assert payload["serviceLevel"] == "FedEx Ground"
    assert payload["billTo"] == 134034
    assert payload["pieces"] == 1
    assert payload["podName"] == "CHALLIGAN"
    assert payload["podDateTime"] == "2026-11-23T14:42:47Z"
    assert payload["events"][0] == {
        "code": "DL",
        "description": "Delivered",
        "eventDateTime": "2026-11-23T09:42:47",
        "city": "Paulsboro",
        "state": "NJ",
        "lat": 0,
        "long": 0,
    }
    assert "timezone" not in payload["events"][0]


def test_fedex_in_transit_has_null_pod_and_handles_intl_location():
    raw = {
        "output": {
            "packages": [
                {
                    "trackingNbr": "880002618099",
                    "keyStatus": "On the way",
                    "keyStatusCD": "IT",
                    "delivered": False,
                    "inTransit": True,
                    "actDeliveryDt": "",
                    "estDeliveryDt": "2026-12-05T00:00:00+00:00",
                    "serviceDesc": "FedEx International Priority",
                    "totalPieces": "2",
                    "pkgLbsWgt": "14.5",
                    "scanEventList": [
                        {
                            "date": "2026-12-01",
                            "time": "11:20:00",
                            "gmtOffset": "+01:00",
                            "status": "On the way",
                            "statusCD": "IT",
                            "scanLocation": "MAXEVILLE FR",
                            "scanDetails": "",
                        }
                    ],
                }
            ]
        }
    }
    job = _fedex_job(pro="880002618099")
    result = parse_fedex_response(raw, job)
    assert result.status == "IN_TRANSIT"
    assert result.delivered is False
    assert result.pod_datetime is None
    assert result.pieces == 2
    assert result.weight == 14.5
    assert result.events[0].location == "MAXEVILLE FR"
    assert result.events[0].city is None
    assert result.events[0].state is None

    ctx = ActivityContext(outcome="found", ml_start=START, ml_end=END, ml_status=3, ml_log="ok")
    payload = build_fedex_activity(job, result, ctx).to_wire_dict()
    assert payload["podDateTime"] is None
    assert payload["events"][0]["eventDateTime"] == "2026-12-01T11:20:00"
    assert "timezone" not in payload["events"][0]
    assert "city" not in payload["events"][0]


def test_fedex_dismisses_us_location_modal_before_fill(tmp_path):
    fixture_raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    url = "https://api.fedex.com/track/v2/shipments"
    session = MockSession(
        {"880002618011": [CapturedResponse(url, 200, fixture_raw)]},
        visible_selectors={"dialog.fxg-u-modal a.js-modal-close"},
    )
    carrier = _fast_fedex(tmp_path)
    jobs = make_jobs(
        ["880002618011"],
        carrier_code="FEDEX",
        tracking_url="https://www.fedex.com/en-us/home.html",
    )

    result = asyncio.run(carrier.track_batch(MockProvider(session), jobs))
    assert result.outcomes["880002618011"] == "found"
    assert ("dialog.fxg-u-modal a.js-modal-close", False) in session.clicked_selectors
    assert session.clicked_selectors[-1] == (FEDEX_CONFIG.submit_selector, False)


def test_probe_find_carrier_config_client_prefix_and_ambiguity(tmp_path):
    from scripts.probe import find_carrier_config

    calix_fedex = CarrierConfig(
        id=5,
        carrierName="FEDEX",
        carrierCode="FEDEX",
        trackingUrl="https://www.fedex.com/en-us/home.html",
        billTo=134034,
        customerName="CALIX NETWORK",
        isActive=True,
    )
    other_calix = calix_fedex.model_copy(
        update={"id": 6, "bill_to": 999999, "customer_name": "CALIX OTHER"}
    )

    cfg, carrier = find_carrier_config([calix_fedex], "calix", "FEDEX", str(tmp_path))
    assert cfg is calix_fedex
    assert isinstance(carrier, FedExCarrier)

    assert find_carrier_config([calix_fedex, other_calix], "calix", "FEDEX", str(tmp_path)) == (None, None)
    cfg_exact, _ = find_carrier_config([calix_fedex, other_calix], "calix network", "FEDEX", str(tmp_path))
    assert cfg_exact is calix_fedex
    cfg_id, _ = find_carrier_config([calix_fedex, other_calix], "134034", "FEDEX", str(tmp_path))
    assert cfg_id is calix_fedex
