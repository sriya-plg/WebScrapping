"""Unit tests for the self-contained AIRP (Airport Drayage) carrier package."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.carriers.airp import (
    AIRP_DEFINITION,
    AIRP_EUF_DEFINITION,
    AIRP_LMT_DEFINITION,
    AirpCarrier,
    AirpEufCarrier,
    AirpLmtCarrier,
    build_airp_activity,
    parse_airp_response,
)
from app.carriers.trypallet import select_matching_order
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext, CarrierActivityPayload
from tests.carriers.trypallet.test_auth_and_client import FakeProvider, FakeTryPalletSession

FIXTURES = Path(__file__).parent / "fixtures"
DELIVERED_FIXTURE = json.loads((FIXTURES / "airp_order_delivered.json").read_text(encoding="utf-8"))
ACTIVE_FIXTURE = json.loads((FIXTURES / "airp_order_active.json").read_text(encoding="utf-8"))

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


def _airp_config(
    *,
    carrier_code: str = "AIRP-LMT",
    tracking_url: str | None = "https://app.trypallet.com/customer-portal/orders/all",
) -> CarrierConfig:
    return CarrierConfig(
        id=102,
        carrierName="Airport Drayage",
        carrierCode=carrier_code,
        trackingUrl=tracking_url,
        billTo=134034,
        customerName="Pegasus",
        isActive=True,
    )


def _airp_job(search_value: str, *, housebill: str = "HB-AIRP-1", config: CarrierConfig | None = None) -> TrackingJob:
    cfg = config or _airp_config()
    return TrackingJob(
        carrier=cfg,
        shipment=ShipmentRef(housebill=housebill, proNumber=search_value, vendorId=cfg.carrier_code),
        search_by="proNumber",
        search_value=search_value,
    )


def test_airp_definition_contract_and_identifiers(tmp_path):
    defn = AIRP_DEFINITION
    assert defn == AIRP_LMT_DEFINITION
    assert defn.code == "AIRP-LMT"
    assert defn.scac == "ATJD"
    assert defn.company_uuid == "62467149-6c94-422f-9a14-f92540081b21"
    assert defn.default_timezone == "America/Los_Angeles"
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

    for ident in ("AIRP-LMT", "AIRP", "ATJD", "AIRPORT_DRAYAGE"):
        assert defn.matches_identifier(ident)

    # AIRP-EUF is a distinct carrier class bound to the same Airport Drayage TryPallet company
    assert AIRP_EUF_DEFINITION.code == "AIRP-EUF"
    assert AIRP_EUF_DEFINITION.company_uuid == "62467149-6c94-422f-9a14-f92540081b21"
    assert AIRP_EUF_DEFINITION.matches_identifier("AIRP-EUF")
    assert not AIRP_EUF_DEFINITION.matches_identifier("AIRP-LMT")

    cfg = _airp_config(tracking_url="https://backend.example/airp")
    carrier = AirpLmtCarrier(cfg, debug_dir=str(tmp_path))
    assert carrier.tracking_url == "https://backend.example/airp"
    assert carrier.company_uuid == "62467149-6c94-422f-9a14-f92540081b21"

    euf_cfg = _airp_config(carrier_code="AIRP-EUF", tracking_url="https://backend.example/airp")
    euf_carrier = AirpEufCarrier(euf_cfg, debug_dir=str(tmp_path))
    assert euf_carrier.code == "AIRP-EUF"
    assert euf_carrier.company_uuid == "62467149-6c94-422f-9a14-f92540081b21"
    euf_parsed = euf_carrier.parse_response(DELIVERED_FIXTURE, _airp_job("801094064", config=euf_cfg))
    assert euf_parsed.carrier_code == "AIRP-EUF"


def test_airp_search_candidates_and_suffix_collision_ranking(tmp_path):
    carrier = AirpCarrier(_airp_config(), debug_dir=str(tmp_path))
    assert carrier.build_search_candidates(_airp_job("139112200")) == ["139112200"]
    assert carrier.build_search_candidates(_airp_job("DFW 23707228")) == ["DFW 23707228", "23707228"]
    assert carrier.build_search_candidates(_airp_job("DFW 139112200A")) == ["DFW 139112200A", "139112200A"]

    # Live AIRP quirk: searching "139112200" returns "DFW 139112200A" BEFORE "DFW 139112200"
    collision_edges = [
        {
            "cursor": "c1",
            "node": {
                "uuid": "order-suffixed-a",
                "name": "000123500",
                "standardOrderFields": {"shipperBillOfLadingNumber": "DFW 139112200A"},
            },
        },
        {
            "cursor": "c2",
            "node": {
                "uuid": "order-exact",
                "name": "000123501",
                "standardOrderFields": {"shipperBillOfLadingNumber": "DFW 139112200"},
            },
        },
    ]
    winner = select_matching_order(collision_edges, "139112200", strip_station_prefix=True)
    assert winner is not None and winner["uuid"] == "order-exact"

    # Searching specifically for the suffixed HAWB matches the suffixed order
    winner_a = select_matching_order(collision_edges, "139112200A", strip_station_prefix=True)
    assert winner_a is not None and winner_a["uuid"] == "order-suffixed-a"

    # Unmatched unsuffixed query must NEVER select a letter-suffixed order
    only_suffixed = [collision_edges[0]]
    assert select_matching_order(only_suffixed, "139112200", strip_station_prefix=True) is None


def test_airp_parse_delivered_fixture_leg_created_quirk_and_no_invented_fields():
    job = _airp_job("801094064", housebill="HB-801094064")
    result = parse_airp_response(DELIVERED_FIXTURE, job)

    assert result.carrier_code == "AIRP-LMT"
    assert result.reference == "DFW 801094064"
    assert result.status == "DELIVERED"
    assert result.raw_status == "CHARGES_FINALIZED"
    assert result.delivered is True
    assert result.destination == "PORTLAND, OR"
    assert result.pieces == 1
    assert result.weight == 745.0
    assert result.service_level == "regular"
    # Driver displayName is null and equipments is [] -> must NEVER invent values
    assert result.raw["driver"] is None
    assert result.raw["equipment"] is None
    # Transfer stop had no signee -> pod_name stays None
    assert result.pod_name is None
    assert result.raw["documents"] and len(result.raw["documents"]) == 1
    assert "preSignedGetUrl" not in json.dumps(result.raw)
    assert result.events
    assert all(len(ev.code or "") <= 50 for ev in result.events)
    # Identical receivedDate & dateMarkedOnHand should not produce duplicate ON_HAND events
    on_hand_events = [ev for ev in result.events if ev.code == "ON_HAND"]
    assert len(on_hand_events) <= 1

    ctx = ActivityContext(outcome="found", ml_start=START, ml_end=END, ml_status=3, ml_log="ok")
    payload = build_airp_activity(job, result, ctx)
    assert isinstance(payload, CarrierActivityPayload)
    wire = payload.to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert wire["housebill"] == "HB-801094064"
    assert wire["carrierCode"] == "AIRP-LMT"
    assert wire["billTo"] == 134034
    assert isinstance(wire["events"], list) and len(wire["events"]) > 0
    assert all("timezone" not in ev and "timeZone" not in ev for ev in wire["events"])
    assert "timezone" not in (result.raw.get("carrier") or {})
    assert json.loads(json.dumps(wire))["carrierCode"] == "AIRP-LMT"


def test_airp_parse_active_fixture_planned_date_to_eta_only():
    job = _airp_job("23707228", housebill="HB-23707228")
    result = parse_airp_response(ACTIVE_FIXTURE, job)

    assert result.carrier_code == "AIRP-LMT"
    assert result.reference == "DFW 23707228"
    assert result.status == "BOOKED"
    assert result.delivered is False
    assert result.origin == "PORTLAND, OR"
    assert result.destination == "VANCOUVER, WA"
    # Scheduled stop appointment / planned deliveryDate maps to eta, NEVER actual delivery_date / pod_datetime
    assert result.eta == "2026-12-02T01:00:00Z"
    assert result.delivery_date is None
    assert result.pod_datetime is None
    assert result.pod_name is None
    assert result.pieces == 1
    assert result.weight == 133.0
    assert result.raw["driver"] is None
    assert result.raw["equipment"] is None

    ctx = ActivityContext(outcome="found", ml_start=START, ml_end=END, ml_status=3, ml_log="ok")
    wire = build_airp_activity(job, result, ctx).to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert not wire["podName"]
    assert wire["podDateTime"] is None


def test_airp_not_found_and_empty_payload_serialization(tmp_path):
    carrier = AirpCarrier(_airp_config(), debug_dir=str(tmp_path))
    job = _airp_job("000000000", housebill="HB-AIRP-NF")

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


def test_airp_async_track_batch_suffix_ranking_and_pagination(tmp_path):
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
                                "uuid": "c-airp",
                                "displayName": "PEGASUS",
                                "company": {
                                    "uuid": AIRP_DEFINITION.company_uuid,
                                    "name": AIRP_DEFINITION.company_name,
                                    "standardCarrierAlphaCode": "ATJD",
                                },
                            }
                        ],
                    }
                }
            }
        if op == "CustomerPortalOrders":
            assert variables["companyFilter"] == AIRP_DEFINITION.company_uuid
            if variables.get("searchText") == "801094064":
                return 200, {
                    "data": {
                        "customerPortalOrders": {
                            "totalCount": 2,
                            "pageInfo": {"hasNextPage": False, "endCursor": "c2"},
                            "edges": [
                                {
                                    "cursor": "c1",
                                    "node": {
                                        "uuid": "wrong-suffixed-order",
                                        "name": "000123451",
                                        "standardOrderFields": {
                                            "shipperBillOfLadingNumber": "DFW 801094064A",
                                        },
                                    },
                                },
                                {
                                    "cursor": "c2",
                                    "node": {
                                        "uuid": DELIVERED_FIXTURE["order"]["uuid"],
                                        "name": DELIVERED_FIXTURE["order"]["name"],
                                        "standardOrderFields": {
                                            "shipperBillOfLadingNumber": "DFW 801094064",
                                        },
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
    carrier = AirpCarrier(_airp_config(), debug_dir=str(tmp_path))
    carrier.definition = AIRP_DEFINITION.model_copy(
        update={"landing_settle_s": 0.0, "inter_pro_delay_s": 0.0, "inter_batch_delay_s": 0.0}
    )

    jobs = [_airp_job("801094064", housebill="HB-1"), _airp_job("111111111", housebill="HB-2")]
    batch = asyncio.run(carrier.track_batch(FakeProvider(session), jobs))

    assert batch.first_error is None
    assert batch.outcomes["801094064"] == "found"
    assert batch.outcomes["111111111"] == "not_found"
    assert detail_calls == [DELIVERED_FIXTURE["order"]["uuid"]]
    parsed = carrier.parse_response(batch.received["801094064"], jobs[0])
    assert parsed.delivered is True
    assert parsed.destination == "PORTLAND, OR"
