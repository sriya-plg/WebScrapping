"""Unit tests for the unified TryPallet carrier plugin (SPEC, BATO, and future codes)."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from app.carriers.registry import CarrierRegistry, carrier_registry, discover_carriers
from app.carriers.trypallet import (
    TRYPALLET_COMPANIES,
    TRYPALLET_CONFIG,
    TryPalletCarrier,
    build_trypallet_activity,
    parse_trypallet_response,
    resolve_company_uuid,
    resolve_trypallet_profile,
    select_matching_order,
)
from app.exceptions import ChallengeError
from app.logging_setup import ROUTINE_CATEGORIES, carrier_var, client_var, run_id_var
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext, CarrierActivityPayload
from tests.carriers.conftest import MockProvider, MockSession

FIXTURES = Path(__file__).parent / "fixtures"
SPEC_ACTIVE = json.loads((FIXTURES / "spec_order_active.json").read_text(encoding="utf-8"))
SPEC_DELIVERED = json.loads((FIXTURES / "spec_order_delivered.json").read_text(encoding="utf-8"))
BATO_ACTIVE = json.loads((FIXTURES / "bato_order_active.json").read_text(encoding="utf-8"))
BATO_DELIVERED = json.loads((FIXTURES / "bato_order_delivered.json").read_text(encoding="utf-8"))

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
START = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
END = datetime(2026, 12, 1, 10, 0, 5, tzinfo=timezone.utc)


class FakeTryPalletSession(MockSession):
    """Test double simulating TryPallet DOM login form + GraphQL ``appSession``."""

    def __init__(
        self,
        *,
        graphql_handler,
        authenticated: bool = False,
        url: str = "https://app.trypallet.com/",
    ) -> None:
        super().__init__()
        self._graphql_handler = graphql_handler
        self.authenticated = authenticated
        self._url = url
        self.login_submissions = 0

    def current_url(self) -> str:
        return self._url

    async def goto(self, url: str) -> None:
        await super().goto(url)
        self._url = (
            "https://app.trypallet.com/customer-portal/orders/all"
            if self.authenticated
            else "https://app.trypallet.com/"
        )

    async def is_visible(self, selector: str, frame: str | None = None) -> bool:
        if selector in {"#email", "#password", 'button[type="submit"]'}:
            return not self.authenticated
        return await super().is_visible(selector, frame=frame)

    async def click(self, selector: str, frame: str | None = None, force: bool = False) -> None:
        await super().click(selector, frame=frame, force=force)
        if selector == 'button[type="submit"]':
            self.login_submissions += 1
            if self.filled_values.get("#email") and self.filled_values.get("#password"):
                self.authenticated = True
                self._url = "https://app.trypallet.com/customer-portal/orders/all"

    async def post_graphql(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        return self._graphql_handler(self, payload)


def _cfg(
    *,
    carrier_code: str = "SPEC",
    carrier_name: str = "TryPallet Carrier",
    bill_to: int = 134034,
    user_name: str | None = "portal@example.com",
    password: str | None = "decrypted-pass-123",
    tracking_url: str | None = "https://app.trypallet.com/customer-portal/orders/all",
) -> CarrierConfig:
    return CarrierConfig(
        id=50,
        carrierName=carrier_name,
        carrierCode=carrier_code,
        trackingUrl=tracking_url,
        billTo=bill_to,
        customerName="Pegasus",
        userName=user_name,
        password=password,
        isActive=True,
    )


def _job(
    search_value: str,
    *,
    config: CarrierConfig | None = None,
    carrier_code: str = "SPEC",
    shipment_bill_to: int | None = None,
    housebill: str = "HB-TP-1",
) -> TrackingJob:
    cfg = config or _cfg(carrier_code=carrier_code)
    return TrackingJob(
        carrier=cfg,
        shipment=ShipmentRef(
            billTo=shipment_bill_to,
            housebill=housebill,
            proNumber=search_value,
            vendorId=cfg.carrier_code,
        ),
        search_by="proNumber",
        search_value=search_value,
    )


def test_unified_trypallet_discovery_and_profile_resolution():
    discovered = discover_carriers()
    assert discovered.count(TryPalletCarrier) == 1

    for code in ("TRYPALLET", "SPEC", "SPEC-MCO", "SSFH", "BATO", "BATO-BTR", "BRBF"):
        assert carrier_registry.resolve_class(code) is TryPalletCarrier

    fresh = CarrierRegistry(discovered)
    assert fresh.resolve_class("SPEC") is TryPalletCarrier
    assert fresh.resolve_class("BATO") is TryPalletCarrier

    spec_profile = resolve_trypallet_profile("SPEC")
    bato_profile = resolve_trypallet_profile("BATO")
    assert spec_profile is not None and spec_profile.company_uuid == "6ddf831b-bae2-48b3-b278-211f5fd17a18"
    assert bato_profile is not None and bato_profile.company_uuid == "25727df7-6997-4623-809f-345fb50e337b"
    assert not hasattr(TRYPALLET_CONFIG, "tracking_url")
    assert not hasattr(TRYPALLET_CONFIG, "bill_to")
    assert not hasattr(TRYPALLET_CONFIG, "password")


def test_company_uuid_resolution_and_dynamic_fallback():
    bato_profile = TRYPALLET_COMPANIES["BATO"]
    me_user = {
        "uuid": "user-1",
        "contacts": [
            {
                "uuid": "1a5b90c0-0fdb-4947-85b0-90693e2dcaf9",
                "displayName": "PEGASUS",
                "company": {
                    "uuid": bato_profile.company_uuid,
                    "name": "Baton Rouge Cargo ",
                    "standardCarrierAlphaCode": "BRBF",
                },
            },
            {
                "uuid": "8f50c8e2-ac03-49d8-b63b-a9705b1b948b",
                "displayName": "PEGASUS",
                "company": {
                    "uuid": TRYPALLET_COMPANIES["SPEC"].company_uuid,
                    "name": TRYPALLET_COMPANIES["SPEC"].company_name,
                    "standardCarrierAlphaCode": "SSFH",
                },
            },
        ],
    }
    assert resolve_company_uuid(me_user, bato_profile) == bato_profile.company_uuid
    assert resolve_company_uuid(me_user, None, carrier_code="SSFH") == TRYPALLET_COMPANIES["SPEC"].company_uuid
    assert resolve_company_uuid(me_user, None, carrier_name="Baton Rouge Cargo") == bato_profile.company_uuid


def test_search_candidates_per_company_and_matching(tmp_path):
    spec_carrier = TryPalletCarrier(_cfg(carrier_code="SPEC"), debug_dir=str(tmp_path))
    assert spec_carrier.build_search_candidates(_job("139107381", carrier_code="SPEC")) == ["139107381"]
    assert spec_carrier.build_search_candidates(_job("  DFW   139107426  ", carrier_code="SPEC")) == [
        "DFW 139107426",
        "139107426",
    ]

    bato_carrier = TryPalletCarrier(_cfg(carrier_code="BATO"), debug_dir=str(tmp_path))
    assert bato_carrier.build_search_candidates(_job("DFW23706511", carrier_code="BATO")) == [
        "DFW23706511",
        "23706511",
    ]
    assert bato_carrier.build_search_candidates(_job("DFW 23706511", carrier_code="BATO")) == [
        "DFW 23706511",
        "23706511",
        "DFW23706511",
    ]

    edges = [
        {
            "cursor": "1",
            "node": {
                "uuid": "bato-unspaced-uuid",
                "name": "000451390",
                "standardOrderFields": {"shipperBillOfLadingNumber": "DFW23706511"},
            },
        },
        {"cursor": "2", "node": BATO_ACTIVE},
    ]
    assert select_matching_order(edges, "23706511")["uuid"] == "bato-unspaced-uuid"
    assert select_matching_order(edges, "DFW 23706511")["uuid"] == "bato-unspaced-uuid"
    assert select_matching_order(edges, "23707164")["uuid"] == BATO_ACTIVE["uuid"]
    assert select_matching_order(edges, "23706511A") is None


def test_spec_delivered_and_active_fixtures_preserve_carrier_code():
    delivered_job = _job("3049401", config=_cfg(carrier_code="SPEC"), housebill="HB-3049401")
    delivered = parse_trypallet_response(SPEC_DELIVERED, delivered_job)
    assert delivered.carrier_code == "SPEC-MCO"
    assert delivered.status == "DELIVERED"
    assert delivered.delivered is True
    assert delivered.destination == "HOPKINS, SC"
    assert delivered.pod_name == "K. Spry"
    assert delivered.pod_datetime == "2026-11-30T19:15:00Z"

    ctx = ActivityContext(outcome="found", ml_start=START, ml_end=END, ml_status=3, ml_log="ok")
    wire = build_trypallet_activity(delivered_job, delivered, ctx).to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert wire["carrierCode"] == "SPEC"
    assert wire["billTo"] == 134034
    assert wire["podName"] == "K. Spry"

    active_job = _job("139107381", config=_cfg(carrier_code="SPEC-MCO"), housebill="HB-139107381")
    active = parse_trypallet_response(SPEC_ACTIVE, active_job)
    assert active.status == "BOOKED"
    assert active.delivered is False
    assert active.origin == "GREER, SC"
    assert active.destination == "HIGHLAND, NC"
    assert active.pod_datetime is None


def test_bato_delivered_and_active_fixtures_and_deleted_docs():
    active_job = _job("23707164", config=_cfg(carrier_code="BATO-BTR"), housebill="23707164")
    active = parse_trypallet_response(BATO_ACTIVE, active_job)
    assert active.carrier_code == "BATO-BTR"
    assert active.status == "BOOKED"
    assert active.delivered is False
    assert active.raw["carrier"]["name"] == "Baton Rouge Cargo"
    assert active.destination == "LEESVILLE, LA"
    assert active.delivery_date is None
    assert active.eta == "2026-12-03T17:30:00Z"

    delivered_job = _job("2228553", config=_cfg(carrier_code="BRBF"), housebill="2228553")
    delivered = parse_trypallet_response(BATO_DELIVERED, delivered_job)
    assert delivered.carrier_code == "BATO-BTR"
    assert delivered.status == "DELIVERED"
    assert delivered.raw_status == "INVOICE_POSTED"
    assert delivered.pod_name == "rel to fa"
    assert delivered.pod_datetime == "2026-11-24T06:00:00Z"
    assert delivered.raw["driver"] is None
    assert len(delivered.raw["documents"]) == 1
    assert delivered.raw["documents"][0]["type"] == "DIGITAL_PROOF_OF_PICKUP"

    wire = build_trypallet_activity(delivered_job, delivered, status="ok", ml_start=START, ml_end=END).to_wire_dict()
    assert set(wire.keys()) == REQUIRED_TMS_KEYS
    assert wire["carrierCode"] == "BRBF"
    assert ISO_UTC_RX.match(wire["podDateTime"])
    assert all("timezone" not in ev and "timeZone" not in ev for ev in wire["events"])


def test_trypallet_login_with_des_credentials_and_unauthenticated_retry(tmp_path, caplog):
    search_calls = {"count": 0}
    spec_uuid = TRYPALLET_COMPANIES["SPEC"].company_uuid

    def gql(sess: FakeTryPalletSession, payload: dict[str, Any]) -> tuple[int, Any]:
        op = payload.get("operationName")
        variables = payload.get("variables") or {}
        if op == "MeAsThirdPartyUser":
            if not sess.authenticated:
                return 200, {"errors": [{"message": "Unauthorized", "extensions": {"code": "UNAUTHENTICATED"}}]}
            return 200, {
                "data": {
                    "meAsThirdPartyUser": {
                        "uuid": "user-1",
                        "contacts": [
                            {
                                "uuid": "c1",
                                "displayName": "PEGASUS",
                                "company": {
                                    "uuid": spec_uuid,
                                    "name": TRYPALLET_COMPANIES["SPEC"].company_name,
                                    "standardCarrierAlphaCode": "SSFH",
                                },
                            }
                        ],
                    }
                }
            }
        if op == "CustomerPortalOrders":
            assert variables["companyFilter"] == spec_uuid
            search_calls["count"] += 1
            if search_calls["count"] == 1:
                sess.authenticated = False
                return 200, {
                    "data": None,
                    "errors": [{"message": "UNAUTHENTICATED", "extensions": {"code": "UNAUTHENTICATED"}}],
                }
            return 200, {
                "data": {
                    "customerPortalOrders": {
                        "totalCount": 1,
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "edges": [{"cursor": "1", "node": SPEC_DELIVERED["order"]}],
                    }
                }
            }
        if op == "OrderDetail":
            return 200, {"data": {"order": SPEC_DELIVERED["order"]}}
        if op == "EtaForCustomerPortal":
            return 200, {"data": {"etaForCustomerPortal": None}}
        return 200, {"data": {}}

    session = FakeTryPalletSession(graphql_handler=gql, authenticated=False)
    cfg = _cfg(carrier_code="SPEC", password="my-secret-password-999")
    carrier = TryPalletCarrier(cfg, debug_dir=str(tmp_path))
    carrier.definition = TRYPALLET_CONFIG.model_copy(
        update={"landing_settle_s": 0.0, "inter_pro_delay_s": 0.0, "inter_batch_delay_s": 0.0}
    )

    with caplog.at_level(logging.INFO):
        run_id_var.set("tp-unified")
        client_var.set("Pegasus")
        carrier_var.set("TRYPALLET")
        batch = asyncio.run(
            carrier.track_batch(MockProvider(session), [_job("3049401", config=cfg)])
        )

    assert batch.first_error is None
    assert batch.outcomes["3049401"] == "found"
    assert session.login_submissions == 2
    assert session.filled_values["#email"] == "portal@example.com"
    assert session.filled_values["#password"] == "my-secret-password-999"
    assert session.state_saved is True

    for record in caplog.records:
        if record.name.startswith("tracker"):
            cat = getattr(record, "category", None)
            if cat is not None:
                assert cat in ROUTINE_CATEGORIES
        assert "my-secret-password-999" not in record.getMessage()


def test_trypallet_missing_credentials_and_persistent_unauth(tmp_path):
    def gql(_sess: FakeTryPalletSession, payload: dict[str, Any]) -> tuple[int, Any]:
        if payload.get("operationName") == "MeAsThirdPartyUser":
            return 200, {"data": {"meAsThirdPartyUser": {"uuid": "u1", "contacts": []}}}
        return 200, {"errors": [{"message": "Unauthorized", "extensions": {"code": "UNAUTHENTICATED"}}]}

    cfg_missing = _cfg(carrier_code="BATO", user_name=None, password=None)
    carrier_missing = TryPalletCarrier(cfg_missing, debug_dir=str(tmp_path))
    carrier_missing.definition = TRYPALLET_CONFIG.model_copy(
        update={"landing_settle_s": 0.0, "inter_pro_delay_s": 0.0, "inter_batch_delay_s": 0.0}
    )
    batch = asyncio.run(
        carrier_missing.track_batch(
            MockProvider(FakeTryPalletSession(graphql_handler=gql, authenticated=False)),
            [_job("23707164", config=cfg_missing)],
        )
    )
    assert batch.error_type == "LoginCredentialsMissingError"

    cfg_ok = _cfg(carrier_code="BATO")
    carrier_unauth = TryPalletCarrier(cfg_ok, debug_dir=str(tmp_path))
    carrier_unauth.definition = TRYPALLET_CONFIG.model_copy(
        update={"landing_settle_s": 0.0, "inter_pro_delay_s": 0.0, "inter_batch_delay_s": 0.0}
    )
    with pytest.raises(ChallengeError, match="UNAUTHENTICATED"):
        asyncio.run(
            carrier_unauth.fetch_orders_paginated(
                FakeTryPalletSession(graphql_handler=gql, authenticated=True),
                search_text="23707164",
            )
        )


def test_trypallet_bill_to_zero_and_not_found(tmp_path):
    cfg = _cfg(bill_to=0, carrier_code="SPEC")
    job = _job("3049401", config=cfg, shipment_bill_to=987654, housebill="HB-987")
    carrier = TryPalletCarrier(cfg, debug_dir=str(tmp_path))
    parsed = carrier.parse_response(SPEC_DELIVERED, job)
    assert parsed.bill_to == "987654"
    wire = carrier.build_activity_payload(job, parsed, status="ok", ml_start=START, ml_end=END).to_wire_dict()
    assert wire["billTo"] == 987654
    assert wire["carrierCode"] == "SPEC"

    not_found = carrier.parse_response([], _job("000000", config=_cfg(carrier_code="BATO")))
    assert not_found.status == "UNKNOWN"
    assert not_found.delivered is False
    assert not_found.events == []
