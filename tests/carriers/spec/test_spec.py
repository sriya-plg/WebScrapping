"""Unit tests for the self-contained SPEC (Special Service Freight Co. of the Carolinas) carrier package."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.carriers.spec import (
    SPEC_DEFINITION,
    SpecCarrier,
    build_spec_activity,
    parse_spec_response,
)
from app.carriers.trypallet import resolve_company_uuid, select_matching_order
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext, CarrierActivityPayload
from tests.carriers.trypallet.test_auth_and_client import FakeProvider, FakeTryPalletSession

FIXTURES = Path(__file__).parent / "fixtures"
DELIVERED_FIXTURE = json.loads((FIXTURES / "spec_order_delivered.json").read_text(encoding="utf-8"))
ACTIVE_FIXTURE = json.loads((FIXTURES / "spec_order_active.json").read_text(encoding="utf-8"))

START = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
END = datetime(2026, 12, 1, 10, 0, 5, tzinfo=timezone.utc)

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


def _spec_config(
    *,
    carrier_code: str = "SPEC-MCO",
    tracking_url: str | None = "https://app.trypallet.com/customer-portal/orders/all",
) -> CarrierConfig:
    return CarrierConfig(
        id=101,
        carrierName="Special Service Freight Co. of the Carolinas",
        carrierCode=carrier_code,
        trackingUrl=tracking_url,
        billTo=134034,
        customerName="Pegasus",
        isActive=True,
    )


def _spec_job(search_value: str, *, housebill: str = "HB-SPEC-1", config: CarrierConfig | None = None) -> TrackingJob:
    cfg = config or _spec_config()
    return TrackingJob(
        carrier=cfg,
        shipment=ShipmentRef(housebill=housebill, proNumber=search_value, vendorId=cfg.carrier_code),
        search_by="proNumber",
        search_value=search_value,
    )


def test_spec_definition_contract_and_identifiers(tmp_path):
    defn = SPEC_DEFINITION
    assert defn.code == "SPEC-MCO"
    assert defn.scac == "SSFH"
    assert defn.company_uuid == "6ddf831b-bae2-48b3-b278-211f5fd17a18"
    assert defn.default_timezone == "America/New_York"
    assert defn.station_prefix_strip is True
    assert defn.browser.engine in {"playwright_stealth", "patchright"}
    assert defn.browser.headless is True
    assert defn.browser.persist_state is True
    assert defn.return_to_tracking_after_submit is False
    assert defn.retry_missing_individually is False

    # Forbidden runtime attributes must never live on CarrierDefinition
    assert not hasattr(defn, "tracking_url")
    assert not hasattr(defn, "bill_to")
    assert not hasattr(defn, "password")

    for ident in ("SPEC-MCO", "SPEC", "SSFH", "SPECIAL_SERVICE", "SPEC_FREIGHT"):
        assert defn.matches_identifier(ident)

    cfg = _spec_config(tracking_url="https://backend.example/spec")
    carrier = SpecCarrier(cfg, debug_dir=str(tmp_path))
    assert carrier.tracking_url == "https://backend.example/spec"
    assert carrier.company_uuid == "6ddf831b-bae2-48b3-b278-211f5fd17a18"


def test_spec_search_candidates_and_hawb_matching(tmp_path):
    carrier = SpecCarrier(_spec_config(), debug_dir=str(tmp_path))
    assert carrier.build_search_candidates(_spec_job("139107381")) == ["139107381"]
    assert carrier.build_search_candidates(_spec_job("  DFW   139107426  ")) == [
        "DFW 139107426",
        "139107426",
    ]

    edges = [
        {
            "cursor": "c1",
            "node": {
                "uuid": "order-plain",
                "name": "1561850",
                "standardOrderFields": {"shipperBillOfLadingNumber": "139107381"},
            },
        },
        {
            "cursor": "c2",
            "node": {
                "uuid": "order-prefixed",
                "name": "1559570",
                "standardOrderFields": {"shipperBillOfLadingNumber": "DFW 139107426"},
            },
        },
    ]
    assert select_matching_order(edges, "139107381", strip_station_prefix=True)["uuid"] == "order-plain"
    assert select_matching_order(edges, "139107426", strip_station_prefix=True)["uuid"] == "order-prefixed"
    assert select_matching_order(edges, "DFW 139107426", strip_station_prefix=True)["uuid"] == "order-prefixed"
    assert select_matching_order(edges, "999999999", strip_station_prefix=True) is None


def test_spec_multi_contact_company_uuid_resolution():
    me_payload = {
        "uuid": "user-1",
        "contacts": [
            {
                "uuid": "8f50c8e2-ac03-49d8-b63b-a9705b1b948b",
                "displayName": "PEGASUS - CLT/GSP/RDU ONLY!",
                "company": {
                    "uuid": "6ddf831b-bae2-48b3-b278-211f5fd17a18",
                    "name": "SPECIAL SERVICE FREIGHT CO. OF THE CAROLINAS, INC",
                    "standardCarrierAlphaCode": "SSFH",
                },
            },
            {
                "uuid": "00c604a2-4a6c-4603-a7bd-12487f5e3810",
                "displayName": "PEGASUS LOGISTICS GROUP",
                "company": {
                    "uuid": "6ddf831b-bae2-48b3-b278-211f5fd17a18",
                    "name": "SPECIAL SERVICE FREIGHT CO. OF THE CAROLINAS, INC",
                    "standardCarrierAlphaCode": "SSFH",
                },
            },
        ],
    }
    assert resolve_company_uuid(me_payload, SPEC_DEFINITION) == "6ddf831b-bae2-48b3-b278-211f5fd17a18"


def test_spec_parse_delivered_fixture_and_tms_payload():
    job = _spec_job("3049401", housebill="HB-3049401")
    result = parse_spec_response(DELIVERED_FIXTURE, job)

    assert result.carrier_code == "SPEC-MCO"
    assert result.reference == "3049401"
    assert result.status == "DELIVERED"
    assert result.raw_status == "CHARGES_FINALIZED"
    assert result.delivered is True
    assert result.destination == "HOPKINS, SC"
    assert result.pod_name == "K. Spry"
    assert result.pod_datetime == "2026-11-30T19:15:00Z"
    assert result.delivery_date == "2026-11-30T19:15:00Z"
    assert result.pieces == 1
    assert result.weight == 256.0
    assert result.service_level == "delivery"
    assert result.raw["driver"] is None
    assert result.raw["equipment"] is None
    assert result.raw["documents"] and len(result.raw["documents"]) == 1
    assert "preSignedGetUrl" not in json.dumps(result.raw)
    assert result.events
    assert all(len(ev.code or "") <= 50 for ev in result.events)

    ctx = ActivityContext(outcome="found", ml_start=START, ml_end=END, ml_status=3, ml_log="ok")
    payload = build_spec_activity(job, result, ctx)
    assert isinstance(payload, CarrierActivityPayload)
    wire = payload.to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert wire["housebill"] == "HB-3049401"
    assert wire["proNumber"] == "3049401"
    assert wire["carrierCode"] == "SPEC-MCO"
    assert wire["billTo"] == 134034
    assert wire["podName"] == "K. Spry"
    assert wire["podDateTime"] is not None
    assert isinstance(wire["events"], list) and len(wire["events"]) > 0
    assert all("timezone" not in ev and "timeZone" not in ev for ev in wire["events"])
    assert "timezone" not in (result.raw.get("carrier") or {})
    # Must serialize cleanly to JSON
    assert json.loads(json.dumps(wire))["podName"] == "K. Spry"


def test_spec_parse_active_fixture_ignores_line_haul_and_does_not_invent_fields():
    job = _spec_job("139107381", housebill="HB-139107381")
    result = parse_spec_response(ACTIVE_FIXTURE, job)

    assert result.carrier_code == "SPEC-MCO"
    assert result.status == "BOOKED"
    assert result.delivered is False
    assert result.origin == "GREER, SC"
    assert result.destination == "HIGHLAND, NC"
    assert result.pod_name is None
    assert result.pod_datetime is None
    assert result.delivery_date is None
    assert result.pieces == 1
    assert result.weight == 240.0
    assert result.raw["driver"] is None
    assert result.raw["equipment"] is None

    ctx = ActivityContext(outcome="found", ml_start=START, ml_end=END, ml_status=3, ml_log="ok")
    wire = build_spec_activity(job, result, ctx).to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert not wire["podName"]
    assert wire["podDateTime"] is None


def test_spec_not_found_and_empty_payload_serialization(tmp_path):
    carrier = SpecCarrier(_spec_config(), debug_dir=str(tmp_path))
    job = _spec_job("000000000", housebill="HB-NF")

    for empty_raw in ([], {}, None, {"order": None, "not_found": True}):
        parsed = carrier.parse_response(empty_raw, job)
        assert parsed.status == "UNKNOWN"
        assert parsed.delivered is False
        assert parsed.events == []

    ctx = ActivityContext(
        outcome="not_found",
        ml_start=START,
        ml_end=END,
        ml_status=5,
        ml_log="not found",
        ml_error="shipment not found on TryPallet",
    )
    wire = carrier.build_activity_payload(job, None, ctx).to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert wire["podDateTime"] is None
    assert wire["mlStatus"] == 5

    wire_kw = carrier.build_activity_payload(
        job,
        None,
        status="not_found",
        ml_start=START,
        ml_end=END,
        error_message="shipment not found on TryPallet",
    ).to_wire_dict()
    assert set(wire_kw.keys()) == REQUIRED_TMS_KEYS


def test_spec_async_track_batch_pagination_and_dedup(tmp_path):
    detail_calls: list[str] = []

    def gql(session: FakeTryPalletSession, payload: dict[str, Any]) -> tuple[int, Any]:
        op = payload.get("operationName")
        variables = payload.get("variables") or {}
        if op == "MeAsThirdPartyUser":
            return 200, {
                "data": {
                    "meAsThirdPartyUser": {
                        "uuid": "user-1",
                        "contacts": [
                            {
                                "uuid": "c1",
                                "displayName": "PEGASUS LOGISTICS GROUP",
                                "company": {
                                    "uuid": SPEC_DEFINITION.company_uuid,
                                    "name": SPEC_DEFINITION.company_name,
                                    "standardCarrierAlphaCode": "SSFH",
                                },
                            }
                        ],
                    }
                }
            }
        if op == "CustomerPortalOrders":
            assert variables["companyFilter"] == SPEC_DEFINITION.company_uuid
            cursor = variables.get("after")
            if variables.get("searchText") == "3049401":
                if cursor is None:
                    return 200, {
                        "data": {
                            "customerPortalOrders": {
                                "totalCount": 2,
                                "pageInfo": {"hasNextPage": True, "endCursor": "cur-1"},
                                "edges": [
                                    {
                                        "cursor": "cur-1",
                                        "node": {
                                            "uuid": "other-order",
                                            "name": "1559000",
                                            "standardOrderFields": {"shipperBillOfLadingNumber": "304940199"},
                                        },
                                    }
                                ],
                            }
                        }
                    }
                return 200, {
                    "data": {
                        "customerPortalOrders": {
                            "totalCount": 2,
                            "pageInfo": {"hasNextPage": False, "endCursor": "cur-2"},
                            "edges": [
                                {
                                    "cursor": "cur-1-dup",
                                    "node": {
                                        "uuid": "other-order",
                                        "name": "1559000",
                                        "standardOrderFields": {"shipperBillOfLadingNumber": "304940199"},
                                    },
                                },
                                {
                                    "cursor": "cur-2",
                                    "node": {
                                        "uuid": DELIVERED_FIXTURE["order"]["uuid"],
                                        "name": DELIVERED_FIXTURE["order"]["name"],
                                        "standardOrderFields": {"shipperBillOfLadingNumber": "3049401"},
                                    },
                                },
                            ],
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
            detail_calls.append(variables["uuid"])
            return 200, {"data": {"order": DELIVERED_FIXTURE["order"]}}
        if op == "EtaForCustomerPortal":
            return 200, {"data": {"etaForCustomerPortal": None}}
        raise AssertionError(f"Unexpected op: {op}")

    session = FakeTryPalletSession(graphql_handler=gql, authenticated=True)
    carrier = SpecCarrier(_spec_config(), debug_dir=str(tmp_path))
    carrier.definition = SPEC_DEFINITION.model_copy(
        update={"landing_settle_s": 0.0, "inter_pro_delay_s": 0.0, "inter_batch_delay_s": 0.0}
    )

    jobs = [_spec_job("3049401", housebill="HB-1"), _spec_job("9999999", housebill="HB-2")]
    batch = asyncio.run(carrier.track_batch(FakeProvider(session), jobs))

    assert batch.first_error is None
    assert batch.outcomes["3049401"] == "found"
    assert batch.outcomes["9999999"] == "not_found"
    assert detail_calls == [DELIVERED_FIXTURE["order"]["uuid"]]
    parsed = carrier.parse_response(batch.received["3049401"], jobs[0])
    assert parsed.delivered is True
    assert parsed.pod_name == "K. Spry"
