"""Unit tests for the East Coast Logistics (EAST) TryPallet carrier package."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from app.carriers.east import (
    EAST_DEFINITION,
    EastCarrier,
    build_east_activity,
    parse_east_response,
)
from app.carriers.trypallet.auth import resolve_company_uuid
from app.carriers.trypallet.mapper import select_matching_order
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext, CarrierActivityPayload
from tests.carriers.conftest import MockProvider, MockSession

FIXTURES = Path(__file__).parent / "fixtures"
ACTIVE_FIXTURE = json.loads((FIXTURES / "east_order_active.json").read_text(encoding="utf-8"))
DELIVERED_FIXTURE = json.loads((FIXTURES / "east_order_delivered.json").read_text(encoding="utf-8"))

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
END = datetime(2026, 12, 1, 11, 20, 3, tzinfo=timezone.utc)


def _east_job(pro: str = "23705774", housebill: str = "23705774", carrier_code: str = "EAST-BDL") -> TrackingJob:
    cfg = CarrierConfig(
        id=20,
        carrierName="East Coast Logistics",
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


def test_east_definition_contract_and_company_resolution():
    defn = EAST_DEFINITION
    assert defn.code == "EAST-BDL"
    assert defn.name == "East Coast Logistics"
    assert defn.scac == "ECGC"
    assert defn.company_uuid == "c0c95c2a-42f2-4374-a3f4-1f4435d21a6e"
    assert defn.default_timezone == "America/New_York"
    assert set(defn.aliases) == {"EAST", "ECGC", "EAST_COAST", "EAST_COAST_LOGISTICS"}
    assert defn.batch_size >= 1
    assert defn.browser.engine in ("playwright_stealth", "patchright")
    assert defn.browser.persist_state is True
    assert not hasattr(defn, "tracking_url")
    assert not hasattr(defn, "bill_to")
    assert not hasattr(defn, "password")

    me_user = {
        "uuid": "user-1",
        "contacts": [
            {
                "uuid": "b98b0efa-36fc-46e2-9d7c-d1fec94b4ad6",
                "displayName": "Pegasus Logistics Group",
                "company": {
                    "uuid": "c0c95c2a-42f2-4374-a3f4-1f4435d21a6e",
                    "name": "East Coast Logistics",
                    "standardCarrierAlphaCode": "ECGC",
                },
            }
        ],
    }
    assert resolve_company_uuid(me_user, defn) == "c0c95c2a-42f2-4374-a3f4-1f4435d21a6e"


def test_east_search_candidates_and_order_matching():
    carrier = EastCarrier()
    assert carrier.build_search_candidates(_east_job(pro="23707161")) == ["23707161"]
    assert carrier.build_search_candidates(_east_job(pro="237-07161")) == ["237-07161", "23707161"]
    assert carrier.build_search_candidates(_east_job(pro="DFW 23707161")) == [
        "DFW 23707161",
        "23707161",
        "DFW23707161",
    ]

    edges = [
        {"cursor": "1", "node": ACTIVE_FIXTURE},
        {"cursor": "2", "node": DELIVERED_FIXTURE["order"]},
    ]
    assert select_matching_order(edges, "23707161")["uuid"] == ACTIVE_FIXTURE["uuid"]
    assert select_matching_order(edges, "23705774")["uuid"] == DELIVERED_FIXTURE["order"]["uuid"]
    assert select_matching_order(edges, "97895820")["uuid"] == DELIVERED_FIXTURE["order"]["uuid"]
    assert select_matching_order(edges, "309814")["uuid"] == ACTIVE_FIXTURE["uuid"]
    assert select_matching_order(edges, "99999999") is None


def test_east_active_fixture_filters_blank_transfer_address():
    job = _east_job(pro="23707161", housebill="23707161")
    result = parse_east_response(ACTIVE_FIXTURE, job)

    assert result.carrier_code == "EAST-BDL"
    assert result.reference == "23707161"
    assert result.status == "BOOKED"
    assert result.raw_status == "PICKUP_SCHEDULED"
    assert result.delivered is False
    assert result.origin == "NEWINGTON, CT"
    assert result.destination is None  # blank TRANSFER address "" ignored & pickup consigneeAddress not copied
    assert result.pickup_date is None
    assert result.delivery_date is None
    assert result.pod_name is None
    assert result.pod_datetime is None
    assert result.pieces == 1
    assert result.weight == 210.0
    assert result.service_level == "pickup"
    assert result.raw["driver"] is None
    assert result.raw["equipment"] is None

    wire = build_east_activity(job, result, status="ok", ml_start=START, ml_end=END).to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert wire["carrierCode"] == "EAST-BDL"
    assert wire["billTo"] == 134034
    assert wire["mlStatus"] == 3
    assert wire["podName"] == ""
    assert wire["podDateTime"] is None
    assert wire["pieces"] == 1
    assert wire["serviceLevel"] == "pickup"
    assert json.dumps(wire)


def test_east_delivered_fixture_maps_pod_eta_events_and_wire_payload():
    job = _east_job(pro="23705774", housebill="23705774", carrier_code="ECGC")
    result = parse_east_response(DELIVERED_FIXTURE, job)

    assert result.carrier_code == "EAST-BDL"
    assert result.reference == "23705774"
    assert result.status == "DELIVERED"
    assert result.delivered is True
    assert result.origin is None
    assert result.destination == "AGAWAM, MA"
    assert result.pod_name == "Charlene"
    assert result.pod_datetime == "2026-11-30T20:11:22Z"
    assert result.delivery_date == "2026-11-30T20:11:22Z"
    assert result.eta == "2026-11-30T16:03:12Z"
    assert result.pieces == 1
    assert result.weight == 564.0
    assert result.service_level == "delivery"
    assert result.raw["mawb"] == "97895820"
    assert len(result.raw["documents"]) == 1

    codes = [ev.code for ev in result.events]
    assert "STOP_COMPLETED_NOTIFICATION_EMAIL" not in codes
    assert codes == [
        "ORDER_CREATED",
        "ON_HAND",
        "OUT_FOR_DELIVERY",
        "DELIVERY_ARRIVED",
        "DELIVERED",
    ]
    assert all(len(ev.code) <= 50 for ev in result.events)

    wire = build_east_activity(job, result, status="ok", ml_start=START, ml_end=END).to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert wire["carrierCode"] == "ECGC"  # preserves backend carrierCode
    assert wire["housebill"] == "23705774"
    assert wire["proNumber"] == "23705774"
    assert wire["billTo"] == 134034
    assert wire["mlStatus"] == 3
    assert wire["podName"] == "Charlene"
    assert wire["podDateTime"] == "2026-11-30T20:11:22Z"
    assert wire["mlProcessTime"] == 3000
    delivered_ev = next(ev for ev in wire["events"] if ev["code"] == "DELIVERED")
    assert delivered_ev["city"] == "AGAWAM"
    assert delivered_ev["state"] == "MA"
    assert delivered_ev["lat"] == pytest.approx(42.057094)
    assert delivered_ev["long"] == pytest.approx(-72.661538)
    assert ISO_UTC_RX.match(delivered_ev["eventDateTime"])
    assert all("timezone" not in ev and "timeZone" not in ev for ev in wire["events"])
    assert "timezone" not in (result.raw.get("carrier") or {})


def test_east_pickup_only_finalized_order_preserves_origin_without_fake_destination():
    pickup_only = {
        "uuid": "a70804af-b254-49c3-b6cf-39ee83e223b2",
        "name": "309531",
        "status": "FINALIZED",
        "detailedStatusV2": "INVOICE_POSTED",
        "hasDriverPod": True,
        "pieceCountFromPackages": 6,
        "weight": 1558,
        "company": {
            "uuid": "c0c95c2a-42f2-4374-a3f4-1f4435d21a6e",
            "name": "East Coast Logistics",
            "timeZone": "America/New_York",
            "standardCarrierAlphaCode": "ECGC",
        },
        "standardOrderFields": {"shipperBillOfLadingNumber": "439922"},
        "shipments": [
            {
                "uuid": "3d279235-7adc-4c11-9232-83d2caf2eb08",
                "shipmentType": "REGULAR",
                "hasSignedPOD": True,
                "standardShipmentFields": {"pickupOrDelivery": "PICKUP", "service": {"name": "pickup"}},
                "consigneeAddress": {"city": "ENFIELD", "state": "CT"},
                "legs": [
                    {
                        "status": "CREATED",
                        "endStop": {
                            "stopType": "PICKUP",
                            "status": "COMPLETED",
                            "completedAt": "2026-11-24T18:30:00.000Z",
                            "proofOfDeliverySignee": None,
                            "address": {"city": "ENFIELD", "state": "CT"},
                        },
                    }
                ],
            }
        ],
    }
    job = _east_job(pro="439922", housebill="439922")
    res = parse_east_response(pickup_only, job)
    assert res.status == "DELIVERED"
    assert res.delivered is True
    assert res.origin == "ENFIELD, CT"
    assert res.destination is None
    assert res.pickup_date == "2026-11-24T18:30:00Z"
    assert res.pieces == 6
    assert res.weight == 1558.0


def test_east_missing_and_not_found_wire_contract():
    job = _east_job(pro="00000000", housebill="HB-MISS")
    not_found_res = parse_east_response([], job)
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
    carrier = EastCarrier(runtime_config=job.carrier)
    model = carrier.build_activity_payload(job, None, ctx)
    assert isinstance(model, CarrierActivityPayload)
    wire = model.to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert wire["housebill"] == "HB-MISS"
    assert wire["proNumber"] == "00000000"
    assert wire["carrierCode"] == "EAST-BDL"
    assert wire["billTo"] == 134034
    assert wire["mlStatus"] == 4
    assert wire["podDateTime"] is None
    assert wire["events"] == []


class _EastGraphQLMockSession(MockSession):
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


def test_east_async_track_batch_found_and_not_found(tmp_path):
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
                                "uuid": "b98b0efa-36fc-46e2-9d7c-d1fec94b4ad6",
                                "displayName": "Pegasus Logistics Group",
                                "company": {
                                    "uuid": EAST_DEFINITION.company_uuid,
                                    "name": "East Coast Logistics",
                                    "standardCarrierAlphaCode": "ECGC",
                                },
                            }
                        ],
                    }
                }
            }
        if op == "CustomerPortalOrders":
            assert variables["companyFilter"] == EAST_DEFINITION.company_uuid
            if variables.get("searchText") == "23705774":
                return 200, {
                    "data": {
                        "customerPortalOrders": {
                            "totalCount": 1,
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "edges": [{"cursor": "1", "node": DELIVERED_FIXTURE["order"]}],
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
            return 200, {"data": {"order": DELIVERED_FIXTURE["order"]}}
        if op == "EtaForCustomerPortal":
            return 200, {"data": {"etaForCustomerPortal": next(iter(DELIVERED_FIXTURE["eta"].values()))}}
        return 200, {"data": {}}

    session = _EastGraphQLMockSession(handler)
    carrier = EastCarrier(debug_dir=str(tmp_path))
    carrier.definition = EAST_DEFINITION.model_copy(
        update={"landing_settle_s": 0.0, "inter_pro_delay_s": 0.0, "inter_batch_delay_s": 0.0}
    )
    jobs = [_east_job(pro="23705774", housebill="HB1"), _east_job(pro="99999999", housebill="HB2")]
    batch = asyncio.run(carrier.track_batch(MockProvider(session), jobs))

    assert batch.missing == []
    assert batch.outcomes["23705774"] == "found"
    assert batch.outcomes["99999999"] == "not_found"
    parsed = carrier.parse_response(batch.received["23705774"], jobs[0])
    assert parsed.status == "DELIVERED"
    assert parsed.pod_name == "Charlene"
