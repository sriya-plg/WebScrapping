"""Unit tests for the Baton Rouge Cargo (BATO) TryPallet carrier package."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from app.carriers.bato import (
    BATO_DEFINITION,
    BatoCarrier,
    build_bato_activity,
    parse_bato_response,
)
from app.carriers.trypallet.auth import resolve_company_uuid
from app.carriers.trypallet.mapper import select_matching_order
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext, CarrierActivityPayload
from tests.carriers.conftest import MockProvider, MockSession

FIXTURES = Path(__file__).parent / "fixtures"
ACTIVE_FIXTURE = json.loads((FIXTURES / "bato_order_active.json").read_text(encoding="utf-8"))
DELIVERED_FIXTURE = json.loads((FIXTURES / "bato_order_delivered.json").read_text(encoding="utf-8"))

REQUIRED_TMS_KEYS = {
    "housebill",
    "proNumber",
    "carrierCode",
    "serviceLevel",
    "billTo",
    "mlStatus",
    "mlLog",
    "mlStartDateTime",
    "mlEndDateTime",
    "mlProcessTime",
    "mlError",
    "reference",
    "pieces",
    "podName",
    "podDateTime",
    "events",
}

ISO_UTC_RX = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
START = datetime(2026, 12, 1, 11, 20, 0, tzinfo=timezone.utc)
END = datetime(2026, 12, 1, 11, 20, 5, tzinfo=timezone.utc)


def _bato_job(pro: str = "2228553", housebill: str = "2228553", carrier_code: str = "BATO-BTR") -> TrackingJob:
    cfg = CarrierConfig(
        id=21,
        carrierName="Baton Rouge Cargo",
        carrierCode=carrier_code,
        trackingUrl="https://app.trypallet.com/customer-portal/orders/all",
        billTo=134034,
        customerName="Pegasus",
        isActive=True,
    )
    return TrackingJob(
        carrier=cfg,
        shipment=ShipmentRef(housebill=housebill, proNumber=pro, vendorId=carrier_code),
        search_by="proNumber",
        search_value=pro,
    )


def test_bato_definition_contract_and_trailing_space_company_resolution():
    defn = BATO_DEFINITION
    assert defn.code == "BATO-BTR"
    assert defn.name == "Baton Rouge Cargo"
    assert defn.scac == "BRBF"
    assert defn.company_uuid == "25727df7-6997-4623-809f-345fb50e337b"
    assert defn.default_timezone == "America/Chicago"
    assert set(defn.aliases) == {"BATO", "BRBF", "BATON_ROUGE", "BATON_ROUGE_CARGO"}
    assert defn.batch_size >= 1
    assert defn.browser.engine in ("playwright_stealth", "patchright")
    assert defn.browser.persist_state is True
    assert not hasattr(defn, "tracking_url")
    assert not hasattr(defn, "bill_to")
    assert not hasattr(defn, "password")

    # Multi-contact account (PEGASUS + ETrac) with TryPallet's real trailing space in company.name
    me_user = {
        "uuid": "user-1",
        "contacts": [
            {
                "uuid": "1a5b90c0-0fdb-4947-85b0-90693e2dcaf9",
                "displayName": "PEGASUS",
                "company": {
                    "uuid": "25727df7-6997-4623-809f-345fb50e337b",
                    "name": "Baton Rouge Cargo ",
                    "standardCarrierAlphaCode": "BRBF",
                },
            },
            {
                "uuid": "629e3495-988f-4d55-9f66-e2884ccc6435",
                "displayName": "ETrac",
                "company": {
                    "uuid": "25727df7-6997-4623-809f-345fb50e337b",
                    "name": "Baton Rouge Cargo ",
                    "standardCarrierAlphaCode": "BRBF",
                },
            },
        ],
    }
    assert resolve_company_uuid(me_user, defn) == "25727df7-6997-4623-809f-345fb50e337b"

    # Name-fallback still succeeds even if company_uuid differed (trailing space stripped)
    alt_defn = defn.model_copy(update={"company_uuid": "other-uuid", "scac": "XXXX"})
    assert resolve_company_uuid(me_user, alt_defn) == "25727df7-6997-4623-809f-345fb50e337b"


def test_bato_search_candidates_and_unspaced_hawb_matching():
    carrier = BatoCarrier()
    assert carrier.build_search_candidates(_bato_job(pro="DFW23706511")) == ["DFW23706511", "23706511"]
    assert carrier.build_search_candidates(_bato_job(pro="DFW 23706511")) == [
        "DFW 23706511",
        "23706511",
        "DFW23706511",
    ]
    assert carrier.build_search_candidates(_bato_job(pro="23707164")) == ["23707164"]

    edges = [
        {
            "cursor": "1",
            "node": {
                "uuid": "bato-unspaced-uuid",
                "name": "000451390",
                "standardOrderFields": {"shipperBillOfLadingNumber": "DFW23706511"},
            },
        },
        {"cursor": "2", "node": ACTIVE_FIXTURE},
    ]
    assert select_matching_order(edges, "23706511")["uuid"] == "bato-unspaced-uuid"
    assert select_matching_order(edges, "DFW 23706511")["uuid"] == "bato-unspaced-uuid"
    assert select_matching_order(edges, "23707164")["uuid"] == ACTIVE_FIXTURE["uuid"]
    assert select_matching_order(edges, "97993336")["uuid"] == ACTIVE_FIXTURE["uuid"]
    assert select_matching_order(edges, "23706511A") is None


def test_bato_active_fixture_ignores_line_haul_and_keeps_planned_date_as_eta():
    job = _bato_job(pro="23707164", housebill="23707164")
    result = parse_bato_response(ACTIVE_FIXTURE, job)

    assert result.carrier_code == "BATO-BTR"
    assert result.reference == "23707164"
    assert result.status == "BOOKED"
    assert result.delivered is False
    assert result.raw["carrier"]["name"] == "Baton Rouge Cargo"  # trailing space stripped
    assert result.origin is None
    assert result.destination == "LEESVILLE, LA"
    assert result.delivery_date is None  # planned standardShipmentFields.deliveryDate is NOT actual delivery
    assert result.pod_name is None
    assert result.pod_datetime is None
    assert result.eta == "2026-12-03T17:30:00Z"
    assert result.pieces == 1
    assert result.weight == 298.0
    assert result.service_level == "commercial_room_of_choice"
    assert result.raw["driver"] is None
    assert result.raw["equipment"] is None

    wire = build_bato_activity(job, result, status="ok", ml_start=START, ml_end=END).to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert wire["carrierCode"] == "BATO-BTR"
    assert wire["billTo"] == 134034
    assert wire["mlStatus"] == 3
    assert wire["podName"] == ""
    assert wire["podDateTime"] is None
    assert json.dumps(wire)


def test_bato_delivered_fixture_handles_leg_created_quirk_order_charges_and_deleted_docs():
    job = _bato_job(pro="2228553", housebill="2228553", carrier_code="BRBF")
    result = parse_bato_response(DELIVERED_FIXTURE, job)

    assert result.carrier_code == "BATO-BTR"
    assert result.reference == "2228553"
    assert result.status == "DELIVERED"
    assert result.raw_status == "INVOICE_POSTED"
    assert result.delivered is True
    assert result.raw["carrier"]["name"] == "Baton Rouge Cargo"
    assert result.raw["carrier"]["scac"] == "BRBF"
    assert result.raw["customer"] == {
        "name": "PEGASUS",
        "uuid": "1a5b90c0-0fdb-4947-85b0-90693e2dcaf9",
    }
    assert result.origin == "BATON ROUGE, LA"
    assert result.destination == "BATON ROUGE, LA"
    assert result.pickup_date == "2026-11-23T22:45:15Z"
    assert result.delivery_date == "2026-11-24T06:00:00Z"
    assert result.pod_name == "rel to fa"
    assert result.pod_datetime == "2026-11-24T06:00:00Z"
    assert result.eta == "2026-11-23T23:57:10Z"
    assert result.pieces == 2
    assert result.weight == 2229.0
    assert result.service_level == "commercial_pickup"
    assert result.raw["driver"] is None  # route.driver.displayName is null -> never invent!
    assert result.raw["equipment"] is None
    assert len(result.raw["documents"]) == 1  # isDeleted=True doc filtered out
    assert result.raw["documents"][0]["type"] == "DIGITAL_PROOF_OF_PICKUP"

    codes = [ev.code for ev in result.events]
    assert codes == [
        "ORDER_CREATED",
        "OUT_FOR_DELIVERY",
        "PICKUP_ARRIVED",
        "PICKUP_COMPLETED",
        "TRANSFER_COMPLETED",
        "FINALIZED",
    ]
    assert [ev.timestamp for ev in result.events] == sorted(ev.timestamp for ev in result.events)
    assert all(len(ev.code) <= 50 for ev in result.events)

    wire = build_bato_activity(job, result, status="ok", ml_start=START, ml_end=END).to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert wire["carrierCode"] == "BRBF"  # preserves backend carrierCode
    assert wire["housebill"] == "2228553"
    assert wire["proNumber"] == "2228553"
    assert wire["billTo"] == 134034
    assert wire["mlStatus"] == 3
    assert wire["mlProcessTime"] == 5000
    assert wire["pieces"] == 2
    assert wire["podName"] == "rel to fa"
    assert wire["podDateTime"] == "2026-11-24T06:00:00Z"
    assert ISO_UTC_RX.match(wire["podDateTime"])
    pickup_ev = next(ev for ev in wire["events"] if ev["code"] == "PICKUP_COMPLETED")
    assert pickup_ev["city"] == "BATON ROUGE"
    assert pickup_ev["state"] == "LA"
    assert pickup_ev["lat"] == pytest.approx(30.536871)
    assert pickup_ev["long"] == pytest.approx(-91.134601)
    assert all("timezone" not in ev and "timeZone" not in ev for ev in wire["events"])
    assert "timezone" not in (result.raw.get("carrier") or {})


def test_bato_missing_and_not_found_wire_contract():
    job = _bato_job(pro="00000000", housebill="HB-BATO-MISS")
    not_found_res = parse_bato_response([], job)
    assert not_found_res.status == "UNKNOWN"
    assert not_found_res.delivered is False
    assert not_found_res.events == []

    ctx = ActivityContext(
        outcome="not_found",
        ml_start=START,
        ml_end=END,
        ml_status=4,
        ml_log="shipment not found",
        ml_error="shipment not found",
    )
    carrier = BatoCarrier(runtime_config=job.carrier)
    model = carrier.build_activity_payload(job, None, ctx)
    assert isinstance(model, CarrierActivityPayload)
    wire = model.to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert wire["housebill"] == "HB-BATO-MISS"
    assert wire["proNumber"] == "00000000"
    assert wire["carrierCode"] == "BATO-BTR"
    assert wire["billTo"] == 134034
    assert wire["mlStatus"] == 4
    assert wire["podDateTime"] is None
    assert wire["events"] == []


class _BatoGraphQLMockSession(MockSession):
    def __init__(self, handler):
        super().__init__()
        self._handler = handler

    async def post_graphql(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
    ):
        return self._handler(payload)

    def current_url(self) -> str:
        return "https://app.trypallet.com/customer-portal/orders/all"


def test_bato_async_track_batch_unspaced_hawb_and_not_found(tmp_path):
    unspaced_order = {
        **DELIVERED_FIXTURE["order"],
        "uuid": "bato-unspaced-detail",
        "standardOrderFields": {
            "hawb": "DFW23706511",
            "shipperBillOfLadingNumber": "DFW23706511",
            "masterAirwayBillOfLadingNumber": "98169613",
        },
    }

    def handler(payload: dict[str, Any]):
        op = payload.get("operationName")
        variables = payload.get("variables") or {}
        if op == "MeAsThirdPartyUser":
            return 200, {
                "data": {
                    "meAsThirdPartyUser": {
                        "uuid": "user-1",
                        "contacts": [
                            {
                                "uuid": "1a5b90c0-0fdb-4947-85b0-90693e2dcaf9",
                                "displayName": "PEGASUS",
                                "company": {
                                    "uuid": BATO_DEFINITION.company_uuid,
                                    "name": "Baton Rouge Cargo ",
                                    "standardCarrierAlphaCode": "BRBF",
                                },
                            }
                        ],
                    }
                }
            }
        if op == "CustomerPortalOrders":
            assert variables["companyFilter"] == BATO_DEFINITION.company_uuid
            if variables.get("searchText") == "23706511":
                return 200, {
                    "data": {
                        "customerPortalOrders": {
                            "totalCount": 1,
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "edges": [{"cursor": "1", "node": unspaced_order}],
                        }
                    }
                }
            return 200, {
                "data": {
                    "customerPortalOrders": {
                        "totalCount": 0,
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "edges": [],
                    }
                }
            }
        if op == "OrderDetail":
            return 200, {"data": {"order": unspaced_order}}
        if op == "EtaForCustomerPortal":
            return 200, {"data": {"etaForCustomerPortal": None}}
        return 200, {"data": {}}

    session = _BatoGraphQLMockSession(handler)
    carrier = BatoCarrier(debug_dir=str(tmp_path))
    carrier.definition = BATO_DEFINITION.model_copy(
        update={"landing_settle_s": 0.0, "inter_pro_delay_s": 0.0, "inter_batch_delay_s": 0.0}
    )
    jobs = [_bato_job(pro="23706511", housebill="HB1"), _bato_job(pro="99999999", housebill="HB2")]
    batch = asyncio.run(carrier.track_batch(MockProvider(session), jobs))

    assert batch.missing == []
    assert batch.outcomes["23706511"] == "found"
    assert batch.outcomes["99999999"] == "not_found"
    parsed = carrier.parse_response(batch.received["23706511"], jobs[0])
    assert parsed.status == "DELIVERED"
    assert parsed.reference == "DFW23706511"
    assert parsed.raw["carrier"]["name"] == "Baton Rouge Cargo"
