"""Unit tests for TryPallet shared config, GraphQL helpers, auth, and BaseTryPalletCarrier."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

from app.browser.base import BrowserProvider, BrowserSession
from app.carriers.trypallet import (
    BaseTryPalletCarrier,
    CUSTOMER_PORTAL_ORDERS_QUERY,
    DOCUMENTS_QUERY,
    EMAIL_SELECTOR,
    ETA_QUERY,
    ME_QUERY,
    ORDER_DETAIL_QUERY,
    PASSWORD_SELECTOR,
    SUBMIT_SELECTOR,
    TryPalletCarrierDefinition,
    build_graphql_payload,
    extract_graphql_data,
    get_portal_login_lock,
    graphql_error_messages,
    is_login_page,
    is_unauthenticated_response,
    login_trypallet,
    probe_session,
    resolve_company_uuid,
    resolve_credentials,
)
from app.carriers.trypallet.auth import _is_navigation_abort_error, detect_challenge_marker
from app.core.exceptions import ChallengeError
from app.logging_setup import redact
from app.models import CarrierConfig, ScrapeBatchResult, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext

START = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
END = datetime(2026, 12, 1, 10, 0, 5, tzinfo=timezone.utc)

EXPECTED_TMS_KEYS = {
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

UNAUTH_BODY = {
    "errors": [
        {
            "message": "Unauthorized",
            "extensions": {"code": "UNAUTHENTICATED"},
        }
    ],
    "data": None,
}


def _sample_me_user() -> dict[str, Any]:
    return {
        "uuid": "user-uuid-001",
        "email": "ops@example.test",
        "contacts": [
            {
                "uuid": "contact-spec",
                "displayName": "PEGASUS LOGISTICS GROUP",
                "company": {
                    "uuid": "6ddf831b-bae2-48b3-b278-211f5fd17a18",
                    "name": "SPECIAL SERVICE FREIGHT CO. OF THE CAROLINAS, INC",
                    "timeZone": "America/New_York",
                    "standardCarrierAlphaCode": "SSFH",
                    "alternateStandardCarrierAlphaCode": "SSFC",
                    "segment": "CARTAGE",
                },
            },
            {
                "uuid": "contact-airp",
                "displayName": "PEGASUS",
                "company": {
                    "uuid": "62467149-6c94-422f-9a14-f92540081b21",
                    "name": "Airport Drayage",
                    "timeZone": "America/Los_Angeles",
                    "standardCarrierAlphaCode": "ATJD",
                    "alternateStandardCarrierAlphaCode": None,
                    "segment": "CARTAGE",
                },
            },
            {
                "uuid": "contact-bato",
                "displayName": "PEGASUS",
                "company": {
                    "uuid": "25727df7-6997-4623-809f-345fb50e337b",
                    "name": "Baton Rouge Cargo ",
                    "timeZone": "America/Chicago",
                    "standardCarrierAlphaCode": "BRBF",
                    "alternateStandardCarrierAlphaCode": None,
                    "segment": "CARTAGE",
                },
            },
        ],
    }


def _sample_order_detail(
    *,
    order_uuid: str = "order-uuid-1",
    hawb: str = "DFW 139112200",
    order_name: str = "000123450",
    shipment_uuid: str = "ship-uuid-1",
    status: str = "FINALIZED",
    detailed_status: str = "CHARGES_FINALIZED",
) -> dict[str, Any]:
    return {
        "uuid": order_uuid,
        "name": order_name,
        "createdAt": "2026-11-25T16:58:57.637Z",
        "updatedAt": "2026-11-30T22:34:16.531Z",
        "status": status,
        "detailedStatus": detailed_status,
        "detailedStatusV2": detailed_status,
        "receivedDate": "2026-11-25T19:21:20.131Z",
        "isOnHand": False,
        "onHold": False,
        "osd": False,
        "pieceCountFromPackages": 2,
        "weight": 420,
        "company": {
            "uuid": "62467149-6c94-422f-9a14-f92540081b21",
            "name": "Airport Drayage",
            "timeZone": "America/Los_Angeles",
            "standardCarrierAlphaCode": "ATJD",
        },
        "contact": {"uuid": "contact-airp", "displayName": "PEGASUS"},
        "standardOrderFields": {
            "hawb": hawb,
            "shipperBillOfLadingNumber": hawb,
            "masterAirwayBillOfLadingNumber": "MAWB-999111",
            "purchaseOrderNumber": "PO-42",
        },
        "shipments": [
            {
                "uuid": "linehaul-ignored",
                "name": "LH-1",
                "status": "FINALIZED",
                "shipmentType": "LINE_HAUL",
                "legs": [],
            },
            {
                "uuid": shipment_uuid,
                "name": f"{order_name}-SHIP-1",
                "status": status,
                "shipmentType": "REGULAR",
                "dateMarkedFinalized": "2026-11-30T22:30:00.000Z",
                "hasSignedPOD": True,
                "standardShipmentFields": {
                    "pickupOrDelivery": "DELIVERY",
                    "deliveryDate": "2026-11-30T20:00:00.000Z",
                    "weight": 420,
                    "service": {"uuid": "svc-1", "name": "delivery"},
                },
                "legs": [
                    {
                        "uuid": "leg-1",
                        "status": "CREATED",
                        "completedAt": "2026-11-30T19:15:00.000Z",
                        "drivers": [],
                        "endStop": {
                            "uuid": "stop-1",
                            "stopType": "DELIVERY",
                            "status": "COMPLETED",
                            "completedAt": "2026-11-30T19:15:00.000Z",
                            "driverCompletedAt": "2026-11-30T19:15:00.000Z",
                            "proofOfDeliverySignee": "Jane Receiver",
                            "timeZone": "America/Los_Angeles",
                            "address": {
                                "name": "ACME RECEIVING",
                                "line1": "100 Main St",
                                "city": "PORTLAND",
                                "state": "OR",
                                "zip": "97201",
                                "country": "UNITED STATES",
                                "latitude": 45.52,
                                "longitude": -122.67,
                                "timeZone": "America/Los_Angeles",
                            },
                        },
                    }
                ],
            },
        ],
        "packages": [
            {
                "uuid": "pkg-1",
                "quantity": 2,
                "weight": 420,
                "type": "SKID",
                "pieces": [
                    {
                        "uuid": "pc-1",
                        "status": "DELIVERED",
                        "deliveredAt": "2026-11-30T19:15:00.000Z",
                        "weight": 420,
                        "quantity": 2,
                        "type": "SKID",
                    }
                ],
            }
        ],
        "orderEvents": [
            {
                "uuid": "ev-1",
                "createdAt": "2026-11-25T16:58:57.637Z",
                "eventType": "ORDER_CREATED",
                "message": "",
                "sourceType": "SYSTEM",
                "targetType": "ORDER",
            },
            {
                "uuid": "ev-2",
                "createdAt": "2026-11-30T19:15:00.000Z",
                "eventType": "STOP_COMPLETED",
                "message": "",
                "sourceType": "USER",
                "targetType": "STOP",
            },
        ],
    }


class _FakeLocator:
    def __init__(self, visible: bool) -> None:
        self._visible = visible

    @property
    def first(self) -> _FakeLocator:
        return self

    async def is_visible(self) -> bool:
        return self._visible


class _FakePage:
    def __init__(self, session: FakeTryPalletSession) -> None:
        self._session = session

    def locator(self, selector: str) -> _FakeLocator:
        visible = self._session.on_login_page and selector in {
            EMAIL_SELECTOR,
            PASSWORD_SELECTOR,
            SUBMIT_SELECTOR,
        }
        return _FakeLocator(visible)

    async def wait_for_selector(self, selector: str, timeout: int = 10_000) -> None:
        if not self._session.on_login_page:
            raise TimeoutError(f"selector {selector} not present")

    async def fill(self, selector: str, value: str) -> None:
        self._session.filled[selector] = value

    async def click(self, selector: str) -> None:
        self._session.clicked.append(selector)
        if selector == SUBMIT_SELECTOR:
            self._session.login_submit_count += 1
            if self._session.on_login_submit is not None:
                self._session.on_login_submit(self._session)

    async def inner_text(self, selector: str) -> str:
        return self._session.body_text


class _FakeAPIResponse:
    def __init__(self, status: int, body: Any) -> None:
        self.status = status
        self._body = body

    async def json(self) -> Any:
        return self._body


class _FakeAPIRequestContext:
    def __init__(self, session: FakeTryPalletSession) -> None:
        self._session = session

    async def post(
        self,
        url: str,
        *,
        data: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> _FakeAPIResponse:
        self._session.graphql_calls.append(
            {
                "url": url,
                "payload": data,
                "headers": headers or {},
            }
        )
        status, body = self._session.graphql_handler(self._session, data)
        return _FakeAPIResponse(status, body)


class _FakeContext:
    def __init__(self, session: FakeTryPalletSession) -> None:
        self.request = _FakeAPIRequestContext(session)


class FakeTryPalletSession(BrowserSession):
    """In-memory Playwright-like session double with zero live network access."""

    def __init__(
        self,
        *,
        graphql_handler: Callable[[FakeTryPalletSession, dict[str, Any]], tuple[int, Any]],
        authenticated: bool = True,
        on_login_page: bool = False,
        blocked: bool = False,
        body_text: str = "",
        initial_url: str = "https://app.trypallet.com/customer-portal/orders/all",
        on_login_submit: Callable[[FakeTryPalletSession], None] | None = None,
    ) -> None:
        self.graphql_handler = graphql_handler
        self.authenticated = authenticated
        self.on_login_page = on_login_page
        self.blocked = blocked
        self.body_text = body_text
        self._url = initial_url
        self.on_login_submit = on_login_submit

        self.visited_urls: list[str] = []
        self.graphql_calls: list[dict[str, Any]] = []
        self.filled: dict[str, str] = {}
        self.clicked: list[str] = []
        self.login_submit_count = 0
        self.save_state_count = 0
        self.closed = False

        self.page = _FakePage(self)
        self.context = _FakeContext(self)

    def current_url(self) -> str:
        return self._url

    async def goto(self, url: str) -> None:
        self.visited_urls.append(url)
        if not self.authenticated:
            self._url = "https://app.trypallet.com/"
            self.on_login_page = True
        else:
            self._url = url
            self.on_login_page = False

    async def save_state(self) -> None:
        self.save_state_count += 1

    async def looks_blocked(self, markers: list[str] | None = None) -> bool:
        return self.blocked

    async def close(self) -> None:
        self.closed = True

    async def fill_and_submit(
        self,
        input_selector: str,
        value: str,
        submit_selector: str,
        *,
        response_url_pattern: str,
        timeout_s: float = 30.0,
        idle_window_s: float = 2.0,
        pre_submit_delay_s: float = 0.0,
        action_min_delay_s: float = 0.0,
        action_max_delay_s: float = 0.0,
    ) -> list[Any]:
        return []

    async def click_first_visible(self, selectors: list[str]) -> bool:
        return False

    async def screenshot(self, path: str) -> None:
        return None

    async def html(self) -> str:
        return f"<html><body>{self.body_text}</body></html>"

    async def wait_for_selector(self, selector: str, timeout_s: float = 15.0) -> None:
        return None

    async def fill(self, selector: str, value: str) -> None:
        await self.page.fill(selector, value)

    async def click(self, selector: str) -> None:
        await self.page.click(selector)

    async def press(self, selector: str, key: str) -> None:
        return None

    async def select_option(self, selector: str, value: str) -> None:
        return None

    async def is_visible(self, selector: str) -> bool:
        return await self.page.locator(selector).is_visible()

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        return None

    async def discover_search_box(self) -> dict[str, Any]:
        return {}

    async def capture_all(
        self,
        action: Callable[[], Any],
        *,
        response_url_pattern: str,
        timeout_s: float = 30.0,
        idle_window_s: float = 2.0,
    ) -> list[Any]:
        await action()
        return []


class FakeProvider(BrowserProvider):
    def __init__(self, session: FakeTryPalletSession) -> None:
        self.session = session
        self.closed = False

    async def open_session(self, key: str) -> BrowserSession:
        return self.session

    async def close(self) -> None:
        self.closed = True


class DummyAirpCarrier(BaseTryPalletCarrier):
    definition = TryPalletCarrierDefinition(
        code="AIRP",
        name="Airport Drayage",
        aliases=("ATJD",),
        company_uuid="62467149-6c94-422f-9a14-f92540081b21",
        company_name="Airport Drayage",
        company_name_prefix="Airport Drayage",
        scac="ATJD",
        default_timezone="America/Los_Angeles",
        page_size=2,
        max_pages=5,
        landing_settle_s=0.0,
        inter_pro_delay_s=0.0,
        inter_batch_delay_s=0.0,
    )


def _make_carrier_config(
    *,
    code: str = "AIRP",
    tracking_url: str | None = "https://app.trypallet.com/customer-portal/orders/all",
    user_name: str | None = None,
    password: str | None = None,
) -> CarrierConfig:
    return CarrierConfig(
        id=42,
        carrierName="Airport Drayage",
        carrierCode=code,
        trackingUrl=tracking_url,
        userName=user_name,
        password=password,
        billTo=134034,
        customerName="Pegasus",
        isActive=True,
    )


def _make_job(
    search_value: str,
    *,
    housebill: str = "HB-100",
    config: CarrierConfig | None = None,
) -> TrackingJob:
    cfg = config or _make_carrier_config()
    return TrackingJob(
        carrier=cfg,
        shipment=ShipmentRef(housebill=housebill, proNumber=search_value, vendorId=cfg.carrier_code),
        search_by="proNumber",
        search_value=search_value,
    )


# ---------------------------------------------------------------------------
# 1. Config & Contract Tests
# ---------------------------------------------------------------------------


def test_trypallet_definition_contract_compliance():
    defn = DummyAirpCarrier.definition
    assert defn.browser.engine in {"playwright_stealth", "patchright"}
    assert defn.browser.headless is True
    assert defn.browser.persist_state is True
    assert defn.return_to_tracking_after_submit is False
    assert defn.retry_missing_individually is False
    assert defn.portal_orders_url == "https://app.trypallet.com/customer-portal/orders/all"

    # Must NEVER carry runtime-only secrets or URLs on CarrierDefinition
    assert not hasattr(defn, "tracking_url")
    assert not hasattr(defn, "bill_to")
    assert not hasattr(defn, "password")


def test_trypallet_carrier_tracking_url_and_activity_payload_contract(tmp_path):
    cfg = _make_carrier_config(tracking_url="https://backend.example/track")
    carrier = DummyAirpCarrier(cfg, debug_dir=str(tmp_path))
    assert carrier.tracking_url == "https://backend.example/track"

    job = _make_job("139112200", config=cfg)
    ctx = ActivityContext(
        outcome="not_found",
        ml_start=START,
        ml_end=END,
        ml_status=5,
        ml_log="not found",
        ml_error="shipment not found on TryPallet",
    )
    wire = carrier.build_activity_payload(job, None, ctx).to_wire_dict()
    assert set(wire.keys()) == EXPECTED_TMS_KEYS
    assert wire["podDateTime"] is None
    assert wire["mlStatus"] == 5

    # Keyword-argument calling form must also work seamlessly
    wire_kw = carrier.build_activity_payload(
        job,
        None,
        status="not_found",
        ml_start=START,
        ml_end=END,
        error_message="not found",
    ).to_wire_dict()
    assert set(wire_kw.keys()) == EXPECTED_TMS_KEYS


def test_trypallet_job_tracking_url_falls_back_to_portal_orders_url(tmp_path):
    cfg = _make_carrier_config(tracking_url=None)
    carrier = DummyAirpCarrier(cfg, debug_dir=str(tmp_path))
    assert carrier.tracking_url is None
    assert carrier._job_tracking_url([_make_job("139112200", config=cfg)]) == (
        "https://app.trypallet.com/customer-portal/orders/all"
    )


def test_parse_response_classify_raw_search_candidates_and_test_doubles(tmp_path):
    cfg = _make_carrier_config()
    carrier = DummyAirpCarrier(cfg, debug_dir=str(tmp_path))

    # Verify search candidates include stripped fallback when prefixed
    assert carrier.build_search_candidates(_make_job("139112200", config=cfg)) == ["139112200"]
    assert carrier.build_search_candidates(_make_job("DFW 139112200", config=cfg)) == [
        "DFW 139112200",
        "139112200",
    ]

    # Verify classify_raw for found vs not_found shapes
    assert carrier.classify_raw([])[0] == "not_found"
    assert carrier.classify_raw({"order": None, "not_found": True})[0] == "not_found"
    detail = _sample_order_detail()
    assert carrier.classify_raw({"order": detail, "eta": None, "documents": None}) == (
        "found",
        {"data_count": 1},
    )

    # Verify parse_response handles envelope, raw order dict, and empty not_found cleanly
    job = _make_job("139112200", config=cfg)
    parsed_env = carrier.parse_response(
        {"order": detail, "eta": {"ship-uuid-1": {"arrivalTime": "2026-11-30T19:00:00Z"}}, "documents": []},
        job,
    )
    assert parsed_env.delivered is True
    assert parsed_env.status == "DELIVERED"
    assert parsed_env.pod_name == "Jane Receiver"

    parsed_direct = carrier.parse_response(detail, job)
    assert parsed_direct.delivered is True

    parsed_nf = carrier.parse_response([], job)
    assert parsed_nf.status == "UNKNOWN"
    assert parsed_nf.delivered is False
    assert parsed_nf.events == []

    # Verify abstract BrowserProvider / BrowserSession test doubles instantiate cleanly
    session = FakeTryPalletSession(graphql_handler=lambda s, p: (200, {}))
    provider = FakeProvider(session)
    assert provider.session is session


# ---------------------------------------------------------------------------
# 2. GraphQL Query & Error Helper Tests
# ---------------------------------------------------------------------------


def test_graphql_queries_and_unauthenticated_helpers():
    assert "meAsThirdPartyUser" in ME_QUERY
    assert "customerPortalOrders" in CUSTOMER_PORTAL_ORDERS_QUERY
    assert "orderEvents" in ORDER_DETAIL_QUERY
    assert "etaForCustomerPortal" in ETA_QUERY
    assert "shipmentV2" in DOCUMENTS_QUERY
    # Never request S3 pre-signed URLs in metadata query
    assert "preSignedGetUrl" not in DOCUMENTS_QUERY

    payload = build_graphql_payload(ME_QUERY, {"x": 1}, operation_name="MeAsThirdPartyUser")
    assert payload == {"query": ME_QUERY, "variables": {"x": 1}, "operationName": "MeAsThirdPartyUser"}

    # Single dict UNAUTHENTICATED (HTTP 200 GraphQL response)
    assert is_unauthenticated_response(UNAUTH_BODY) is True
    # Batched 1-element list UNAUTHENTICATED (observed live on TryPallet)
    assert is_unauthenticated_response([UNAUTH_BODY]) is True
    # Original error 401 variant
    assert (
        is_unauthenticated_response(
            {"errors": [{"message": "Forbidden", "extensions": {"originalError": {"statusCode": 401}}}]}
        )
        is True
    )
    # Normal response and unrelated error
    assert is_unauthenticated_response({"data": {"meAsThirdPartyUser": {"uuid": "u1"}}}) is False
    assert is_unauthenticated_response({"errors": [{"message": "Validation failed", "extensions": {"code": "BAD_USER_INPUT"}}]}) is False

    assert graphql_error_messages([UNAUTH_BODY]) == ["[UNAUTHENTICATED] Unauthorized"]
    assert extract_graphql_data([{"data": {"order": {"uuid": "o1"}}}], "order") == {"uuid": "o1"}


# ---------------------------------------------------------------------------
# 3. Credential Precedence & Secret Redaction Tests
# ---------------------------------------------------------------------------


def test_credential_resolution_precedence_and_secret_redaction(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "# TryPallet test dotenv",
                'export TRYPALLET_USERNAME="dotenv-shared@example.test"',
                "TRYPALLET_PASSWORD='dotenv-shared-secret' # inline comment",
                'TRYPALLET_SPEC_USERNAME="dotenv-spec@example.test"',
                'TRYPALLET_SPEC_PASSWORD="dotenv-spec-secret"',
            ]
        ),
        encoding="utf-8",
    )

    # 1) runtime_config takes top precedence
    cfg = _make_carrier_config(code="SPEC", user_name="cfg@example.test", password="cfg-secret-value")
    creds = resolve_credentials(
        cfg,
        "SPEC",
        env={
            "TRYPALLET_SPEC_USERNAME": "env-spec@example.test",
            "TRYPALLET_SPEC_PASSWORD": "env-spec-secret",
            "TRYPALLET_USERNAME": "env-shared@example.test",
            "TRYPALLET_PASSWORD": "env-shared-secret",
        },
        env_file=env_file,
    )
    assert creds is not None
    assert creds.username == "cfg@example.test"
    assert creds.password == "cfg-secret-value"
    assert creds.source == "runtime_config"
    assert "cfg-secret-value" not in repr(creds)
    assert redact("leaked cfg-secret-value here") == "leaked *** here"

    # 2) Carrier-specific env overrides shared env & .env
    creds2 = resolve_credentials(
        None,
        "SPEC",
        env={
            "TRYPALLET_SPEC_USERNAME": "env-spec@example.test",
            "TRYPALLET_SPEC_PASSWORD": "env-spec-secret-999",
            "TRYPALLET_USERNAME": "env-shared@example.test",
            "TRYPALLET_PASSWORD": "env-shared-secret",
        },
        env_file=env_file,
    )
    assert creds2 is not None
    assert creds2.username == "env-spec@example.test"
    assert creds2.password == "env-spec-secret-999"
    assert redact("pw=env-spec-secret-999") == "pw=***"

    # 3) Shared env overrides .env
    creds3 = resolve_credentials(
        None,
        "AIRP",
        env={
            "TRYPALLET_USERNAME": "env-shared@example.test",
            "TRYPALLET_PASSWORD": "env-shared-secret-888",
        },
        env_file=env_file,
    )
    assert creds3 is not None
    assert creds3.username == "env-shared@example.test"
    assert creds3.password == "env-shared-secret-888"
    assert redact("pw=env-shared-secret-888") == "pw=***"

    # 4) .env fallback (scoped first, then shared) WITHOUT mutating os.environ
    before_keys = set(os.environ.keys())
    creds4_scoped = resolve_credentials(None, "SPEC", env={}, env_file=env_file)
    assert creds4_scoped is not None
    assert creds4_scoped.username == "dotenv-spec@example.test"
    assert creds4_scoped.password == "dotenv-spec-secret"
    assert redact("pw=dotenv-spec-secret") == "pw=***"

    creds4_shared = resolve_credentials(None, "EAST", env={}, env_file=env_file)
    assert creds4_shared is not None
    assert creds4_shared.username == "dotenv-shared@example.test"
    assert creds4_shared.password == "dotenv-shared-secret"
    assert set(os.environ.keys()) == before_keys

    # 5) Missing credentials -> None
    assert resolve_credentials(None, "EAST", env={}, env_file=tmp_path / "missing.env") is None


# ---------------------------------------------------------------------------
# 4. Company UUID Resolution Tests
# ---------------------------------------------------------------------------


def test_resolve_company_uuid_exact_and_fallbacks():
    user = _sample_me_user()

    # Exact UUID match
    assert resolve_company_uuid(user, DummyAirpCarrier.definition) == "62467149-6c94-422f-9a14-f92540081b21"

    # Fallback via alternate SCAC when UUID differs
    alt_scac_defn = DummyAirpCarrier.definition.model_copy(
        update={
            "code": "SPEC",
            "company_uuid": "stale-uuid",
            "company_name": "Wrong Name",
            "company_name_prefix": "Wrong",
            "scac": "SSFC",
        }
    )
    assert resolve_company_uuid(user, alt_scac_defn) == "6ddf831b-bae2-48b3-b278-211f5fd17a18"

    # Fallback via stripped company name (handles Baton Rouge Cargo trailing space!)
    bato_name_defn = DummyAirpCarrier.definition.model_copy(
        update={
            "code": "BATO",
            "company_uuid": "stale-uuid",
            "company_name": "Baton Rouge Cargo",
            "company_name_prefix": "Baton Rouge",
            "scac": "NOPE",
        }
    )
    assert resolve_company_uuid(user, bato_name_defn) == "25727df7-6997-4623-809f-345fb50e337b"

    # Fallback via prefix
    prefix_defn = DummyAirpCarrier.definition.model_copy(
        update={
            "code": "SPEC",
            "company_uuid": "stale-uuid",
            "company_name": "Different",
            "company_name_prefix": "SPECIAL SERVICE FREIGHT",
            "scac": "NOPE",
        }
    )
    assert resolve_company_uuid(user, prefix_defn) == "6ddf831b-bae2-48b3-b278-211f5fd17a18"

    # Unmatched falls back to configured UUID safely
    unknown_defn = DummyAirpCarrier.definition.model_copy(
        update={
            "company_uuid": "fallback-uuid",
            "company_name": "Missing Co",
            "company_name_prefix": "Missing",
            "scac": "XXXX",
        }
    )
    assert resolve_company_uuid(user, unknown_defn) == "fallback-uuid"


def test_challenge_marker_detection_word_boundaries_and_portal_skip():
    # Normal portal text on /customer-portal/orders/all must NEVER false-trigger
    assert (
        detect_challenge_marker(
            "Orders grid: HAWB MFA123 confirmation, ref 2FA, two-factor shipping notes",
            current_url="https://app.trypallet.com/customer-portal/orders/all",
        )
        is None
    )
    # Word-boundary matching prevents substring false positives even on auth URLs
    assert (
        detect_challenge_marker(
            "Welcome to Tenet. Ref MFA123 confirmation code 2FA99.",
            current_url="https://app.trypallet.com/",
        )
        is None
    )
    # Real MFA / 2FA / CAPTCHA prompts on login URLs still trigger cleanly
    assert (
        detect_challenge_marker(
            "Enter your MFA code to continue",
            current_url="https://app.trypallet.com/",
        )
        == "mfa"
    )
    assert (
        detect_challenge_marker(
            "Enter 2FA code from your authenticator app",
            current_url="https://app.trypallet.com/login",
        )
        == "2fa"
    )
    assert (
        detect_challenge_marker(
            "Please verify you are human (Cloudflare Turnstile)",
            current_url="https://app.trypallet.com/",
        )
        is not None
    )

    assert _is_navigation_abort_error(RuntimeError("Page.goto: net::ERR_ABORTED at https://app.trypallet.com/")) is True
    assert _is_navigation_abort_error(RuntimeError("Navigation interrupted by another navigation")) is True
    assert _is_navigation_abort_error(RuntimeError("net::ERR_NAME_NOT_RESOLVED")) is False


def test_async_login_and_open_page_recover_from_err_aborted(tmp_path):
    """Simulate TryPallet SPA redirecting to '/' concurrently with session.goto (net::ERR_ABORTED)."""

    class _AbortingGotoSession(FakeTryPalletSession):
        def __init__(self, *args, abort_modes: list[str], **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self._abort_modes = list(abort_modes)
            self.goto_attempts = 0

        async def goto(self, url: str) -> None:
            self.goto_attempts += 1
            self.visited_urls.append(url)
            mode = self._abort_modes.pop(0) if self._abort_modes else "ok"
            if mode == "abort_landed_on_login":
                # SPA redirect beat goto and landed on login screen
                self._url = "https://app.trypallet.com/"
                self.on_login_page = True
                raise RuntimeError(f"Page.goto: net::ERR_ABORTED at {url}")
            if mode == "abort_retry_needed":
                # Transient abort while still on old page -> retry succeeds
                raise RuntimeError("Navigation interrupted by another navigation")
            await super().goto(url)

    def on_submit(session: FakeTryPalletSession) -> None:
        session.authenticated = True
        session.on_login_page = False
        session._url = "https://app.trypallet.com/customer-portal/orders/all"

    def gql(session: FakeTryPalletSession, payload: dict[str, Any]) -> tuple[int, Any]:
        if not session.authenticated:
            return 200, UNAUTH_BODY
        return 200, {"data": {"meAsThirdPartyUser": _sample_me_user()}}

    # 1) Mid-session login where SPA redirect aborts goto and lands directly on login page
    session1 = _AbortingGotoSession(
        graphql_handler=gql,
        authenticated=False,
        on_login_page=False,
        initial_url="https://app.trypallet.com/customer-portal/orders/all",
        on_login_submit=on_submit,
        abort_modes=["abort_landed_on_login"],
    )
    user = asyncio.run(
        login_trypallet(
            session1,
            username="ops@example.test",
            password="pw",
            post_login_timeout_s=1.0,
            poll_interval_s=0.01,
        )
    )
    assert user["uuid"] == "user-uuid-001"
    assert session1.goto_attempts == 1
    assert session1.login_submit_count == 1
    assert session1.save_state_count == 1

    # 2) _open_tracking_page where first goto aborts transiently and retries, then logs in
    session2 = _AbortingGotoSession(
        graphql_handler=gql,
        authenticated=False,
        on_login_page=False,
        initial_url="about:blank",
        on_login_submit=on_submit,
        abort_modes=["abort_retry_needed", "ok", "abort_landed_on_login"],
    )
    cfg = _make_carrier_config(user_name="ops@example.test", password="pw")
    carrier = DummyAirpCarrier(cfg, debug_dir=str(tmp_path))
    asyncio.run(
        carrier._open_tracking_page(
            session2,
            "https://app.trypallet.com/customer-portal/orders/all",
            [],
        )
    )
    assert session2.login_submit_count == 1
    assert session2.save_state_count == 1
    assert carrier.company_uuid == "62467149-6c94-422f-9a14-f92540081b21"


# ---------------------------------------------------------------------------
# 5. Auth Flow, Cached Session, Expired Session, Mid-Session Re-Auth, Challenges
# ---------------------------------------------------------------------------


def test_async_cached_session_reused_without_login(tmp_path):
    def gql(session: FakeTryPalletSession, payload: dict[str, Any]) -> tuple[int, Any]:
        op = payload.get("operationName")
        if op == "MeAsThirdPartyUser":
            return 200, {"data": {"meAsThirdPartyUser": _sample_me_user()}}
        raise AssertionError(f"Unexpected op: {op}")

    session = FakeTryPalletSession(graphql_handler=gql, authenticated=True, on_login_page=False)
    carrier = DummyAirpCarrier(_make_carrier_config(), debug_dir=str(tmp_path))

    asyncio.run(
        carrier._open_tracking_page(
            session,
            "https://app.trypallet.com/customer-portal/orders/all",
            [],
        )
    )

    assert session.login_submit_count == 0
    assert session.save_state_count == 0
    assert carrier.company_uuid == "62467149-6c94-422f-9a14-f92540081b21"


def test_async_expired_session_and_login_redirect_auto_relogins_and_saves_state(tmp_path):
    def on_submit(session: FakeTryPalletSession) -> None:
        session.authenticated = True
        session.on_login_page = False
        session._url = "https://app.trypallet.com/customer-portal/orders/all"

    def gql(session: FakeTryPalletSession, payload: dict[str, Any]) -> tuple[int, Any]:
        if not session.authenticated:
            return 200, [UNAUTH_BODY]
        if payload.get("operationName") == "MeAsThirdPartyUser":
            return 200, {"data": {"meAsThirdPartyUser": _sample_me_user()}}
        raise AssertionError(f"Unexpected op: {payload.get('operationName')}")

    session = FakeTryPalletSession(
        graphql_handler=gql,
        authenticated=False,
        on_login_page=True,
        on_login_submit=on_submit,
    )
    cfg = _make_carrier_config(user_name="ops@example.test", password="super-secret-login-pw")
    carrier = DummyAirpCarrier(cfg, debug_dir=str(tmp_path))

    asyncio.run(
        carrier._open_tracking_page(
            session,
            "https://app.trypallet.com/customer-portal/orders/all",
            [],
        )
    )

    assert session.login_submit_count == 1
    assert session.filled[EMAIL_SELECTOR] == "ops@example.test"
    assert session.filled[PASSWORD_SELECTOR] == "super-secret-login-pw"
    assert session.save_state_count == 1
    assert carrier.company_uuid == "62467149-6c94-422f-9a14-f92540081b21"


def test_async_mid_session_unauthenticated_triggers_one_shot_reauth_and_retry(tmp_path):
    orders_attempts = {"count": 0}

    def on_submit(session: FakeTryPalletSession) -> None:
        session.authenticated = True
        session.on_login_page = False
        session._url = "https://app.trypallet.com/customer-portal/orders/all"

    def gql(session: FakeTryPalletSession, payload: dict[str, Any]) -> tuple[int, Any]:
        op = payload.get("operationName")
        if op == "MeAsThirdPartyUser":
            if not session.authenticated:
                return 200, UNAUTH_BODY
            return 200, {"data": {"meAsThirdPartyUser": _sample_me_user()}}
        if op == "CustomerPortalOrders":
            orders_attempts["count"] += 1
            if orders_attempts["count"] == 1:
                # Simulate mid-batch cookie expiration returning HTTP 200 UNAUTHENTICATED
                session.authenticated = False
                return 200, UNAUTH_BODY
            return 200, {
                "data": {
                    "customerPortalOrders": {
                        "totalCount": 1,
                        "pageInfo": {"hasNextPage": False, "endCursor": "c1"},
                        "edges": [
                            {
                                "cursor": "c1",
                                "node": {
                                    "uuid": "order-1",
                                    "name": "1001",
                                    "standardOrderFields": {"shipperBillOfLadingNumber": "DFW 139112200"},
                                },
                            }
                        ],
                    }
                }
            }
        raise AssertionError(f"Unexpected op: {op}")

    session = FakeTryPalletSession(
        graphql_handler=gql,
        authenticated=True,
        on_login_submit=on_submit,
    )
    cfg = _make_carrier_config(user_name="ops@example.test", password="mid-session-password")
    carrier = DummyAirpCarrier(cfg, debug_dir=str(tmp_path))

    edges = asyncio.run(carrier.fetch_orders_paginated(session, search_text="139112200"))

    assert orders_attempts["count"] == 2
    assert session.login_submit_count == 1
    assert session.save_state_count == 1
    assert len(edges) == 1
    assert edges[0]["node"]["uuid"] == "order-1"


def test_async_persistent_unauthenticated_after_reauth_raises_challenge_error(tmp_path):
    def on_submit(session: FakeTryPalletSession) -> None:
        session.authenticated = True
        session.on_login_page = False

    def gql(session: FakeTryPalletSession, payload: dict[str, Any]) -> tuple[int, Any]:
        if payload.get("operationName") == "MeAsThirdPartyUser" and session.authenticated:
            return 200, {"data": {"meAsThirdPartyUser": _sample_me_user()}}
        return 200, UNAUTH_BODY

    session = FakeTryPalletSession(
        graphql_handler=gql,
        authenticated=False,
        on_login_submit=on_submit,
    )
    cfg = _make_carrier_config(user_name="ops@example.test", password="pw")
    carrier = DummyAirpCarrier(cfg, debug_dir=str(tmp_path))

    with pytest.raises(ChallengeError, match="remained UNAUTHENTICATED"):
        asyncio.run(
            carrier.graphql_request(
                session,
                ORDER_DETAIL_QUERY,
                {"uuid": "order-1"},
                operation_name="OrderDetail",
            )
        )
    assert session.login_submit_count == 1


def test_async_login_challenges_missing_creds_captcha_and_invalid_password(tmp_path):
    def unauth_gql(session: FakeTryPalletSession, payload: dict[str, Any]) -> tuple[int, Any]:
        return 200, UNAUTH_BODY

    # 1) Missing credentials -> ChallengeError
    session_missing = FakeTryPalletSession(graphql_handler=unauth_gql, authenticated=False)
    with pytest.raises(ChallengeError, match="requires both username and password"):
        asyncio.run(login_trypallet(session_missing, username="", password=""))

    # 2) CAPTCHA / MFA marker -> ChallengeError before touching form
    session_captcha = FakeTryPalletSession(
        graphql_handler=unauth_gql,
        authenticated=False,
        on_login_page=True,
        body_text="Please verify you are human to continue (Cloudflare Turnstile)",
    )
    with pytest.raises(ChallengeError, match="CAPTCHA/MFA"):
        asyncio.run(
            login_trypallet(
                session_captcha,
                username="ops@example.test",
                password="pw",
                post_login_timeout_s=0.2,
                poll_interval_s=0.01,
            )
        )
    assert session_captcha.login_submit_count == 0

    # 3) Invalid credentials banner -> ChallengeError
    def on_bad_submit(session: FakeTryPalletSession) -> None:
        session.body_text = "Invalid email or password"

    session_bad_pw = FakeTryPalletSession(
        graphql_handler=unauth_gql,
        authenticated=False,
        on_login_page=True,
        on_login_submit=on_bad_submit,
    )
    with pytest.raises(ChallengeError, match="login rejected"):
        asyncio.run(
            login_trypallet(
                session_bad_pw,
                username="ops@example.test",
                password="wrong",
                post_login_timeout_s=0.2,
                poll_interval_s=0.01,
            )
        )
    assert session_bad_pw.save_state_count == 0


def test_async_is_login_page_detection_and_portal_lock_serialization(tmp_path):
    def on_submit(session: FakeTryPalletSession) -> None:
        session.authenticated = True
        session.on_login_page = False
        session._url = "https://app.trypallet.com/customer-portal/orders/all"

    def gql(session: FakeTryPalletSession, payload: dict[str, Any]) -> tuple[int, Any]:
        if not session.authenticated:
            return 200, UNAUTH_BODY
        return 200, {"data": {"meAsThirdPartyUser": _sample_me_user()}}

    session = FakeTryPalletSession(
        graphql_handler=gql,
        authenticated=False,
        on_login_page=True,
        initial_url="https://app.trypallet.com/",
        on_login_submit=on_submit,
    )
    cfg = _make_carrier_config(user_name="ops@example.test", password="pw")
    carrier = DummyAirpCarrier(cfg, debug_dir=str(tmp_path))

    async def _run() -> None:
        assert await is_login_page(session) is True
        assert await probe_session(session) is None
        lock_a = get_portal_login_lock()
        lock_b = get_portal_login_lock()
        assert lock_a is lock_b

        u1, u2 = await asyncio.gather(
            carrier._ensure_authenticated(session),
            carrier._ensure_authenticated(session),
        )
        assert u1["uuid"] == "user-uuid-001"
        assert u2["uuid"] == "user-uuid-001"
        assert await is_login_page(session) is False

    asyncio.run(_run())
    # Second concurrent waiter sees freshly authenticated session under lock -> only 1 login!
    assert session.login_submit_count == 1
    assert session.save_state_count == 1


# ---------------------------------------------------------------------------
# 6. Relay Cursor Pagination & Deduplication Tests
# ---------------------------------------------------------------------------


def test_async_fetch_orders_paginated_multi_page_dedup_and_max_pages(tmp_path):
    pages = {
        None: {
            "totalCount": 6,
            "pageInfo": {"hasNextPage": True, "endCursor": "cursor-1"},
            "edges": [
                {"cursor": "c1", "node": {"uuid": "u1", "name": "101"}},
                {"cursor": "c2", "node": {"uuid": "u2", "name": "102"}},
            ],
        },
        "cursor-1": {
            "totalCount": 6,
            "pageInfo": {"hasNextPage": True, "endCursor": "cursor-2"},
            "edges": [
                # u2 duplicated across page boundary!
                {"cursor": "c2-dup", "node": {"uuid": "u2", "name": "102"}},
                {"cursor": "c3", "node": {"uuid": "u3", "name": "103"}},
            ],
        },
        "cursor-2": {
            "totalCount": 6,
            "pageInfo": {"hasNextPage": False, "endCursor": "cursor-3"},
            "edges": [
                {"cursor": "c4", "node": {"uuid": "u4", "name": "104"}},
            ],
        },
    }
    seen_vars: list[dict[str, Any]] = []

    def gql(session: FakeTryPalletSession, payload: dict[str, Any]) -> tuple[int, Any]:
        variables = payload["variables"]
        seen_vars.append(dict(variables))
        return 200, {"data": {"customerPortalOrders": pages[variables.get("after")]}}

    session = FakeTryPalletSession(graphql_handler=gql, authenticated=True)
    carrier = DummyAirpCarrier(_make_carrier_config(), debug_dir=str(tmp_path))

    edges = asyncio.run(
        carrier.fetch_orders_paginated(
            session,
            search_text="2370",
            status_buckets=[{"statusIn": ["DELIVERED"]}],
            date_filters={"createdAtDateFilters": {"startFilterValue": "2026-11-01T00:00:00Z"}},
            page_size=2,
            max_pages=5,
        )
    )
    assert [e["node"]["uuid"] for e in edges] == ["u1", "u2", "u3", "u4"]
    assert [v["after"] for v in seen_vars] == [None, "cursor-1", "cursor-2"]
    assert seen_vars[0]["companyFilter"] == "62467149-6c94-422f-9a14-f92540081b21"
    assert seen_vars[0]["orderStatusBuckets"] == [{"statusIn": ["DELIVERED"]}]
    assert seen_vars[0]["createdAtDateFilters"] == {"startFilterValue": "2026-11-01T00:00:00Z"}

    # Verify max_pages cap stops early
    edges_capped = asyncio.run(carrier.fetch_orders_paginated(session, page_size=2, max_pages=1))
    assert [e["node"]["uuid"] for e in edges_capped] == ["u1", "u2"]


# ---------------------------------------------------------------------------
# 7. End-to-End track_batch / scrape_chunk / Ranking / Extras Resilience Tests
# ---------------------------------------------------------------------------


def test_async_track_batch_ranking_dedup_not_found_and_optional_eta_resilience(tmp_path):
    detail_calls: list[str] = []
    eta_calls: list[str] = []
    doc_calls: list[str] = []

    order_detail = _sample_order_detail(
        order_uuid="order-exact-139112200",
        hawb="DFW 139112200",
        shipment_uuid="ship-regular-1",
    )

    def gql(session: FakeTryPalletSession, payload: dict[str, Any]) -> tuple[int, Any]:
        op = payload.get("operationName")
        variables = payload.get("variables") or {}
        if op == "MeAsThirdPartyUser":
            return 200, {"data": {"meAsThirdPartyUser": _sample_me_user()}}
        if op == "CustomerPortalOrders":
            query_text = variables.get("searchText")
            if query_text in {"139112200", "DFW 139112200"}:
                # Reproduces live AIRP quirk: suffixed "DFW 139112200A" comes BEFORE exact "DFW 139112200"
                return 200, {
                    "data": {
                        "customerPortalOrders": {
                            "totalCount": 2,
                            "pageInfo": {"hasNextPage": False, "endCursor": "c2"},
                            "edges": [
                                {
                                    "cursor": "c1",
                                    "node": {
                                        "uuid": "order-suffixed-139112200A",
                                        "name": "000123451",
                                        "standardOrderFields": {
                                            "shipperBillOfLadingNumber": "DFW 139112200A",
                                        },
                                    },
                                },
                                {
                                    "cursor": "c2",
                                    "node": {
                                        "uuid": "order-exact-139112200",
                                        "name": "000123450",
                                        "standardOrderFields": {
                                            "shipperBillOfLadingNumber": "DFW 139112200",
                                        },
                                    },
                                },
                            ],
                        }
                    }
                }
            if query_text == "999999999":
                # Only an unrelated suffixed order returned -> must NOT match!
                return 200, {
                    "data": {
                        "customerPortalOrders": {
                            "totalCount": 1,
                            "pageInfo": {"hasNextPage": False, "endCursor": "c9"},
                            "edges": [
                                {
                                    "cursor": "c9",
                                    "node": {
                                        "uuid": "order-other",
                                        "name": "000999",
                                        "standardOrderFields": {
                                            "shipperBillOfLadingNumber": "DFW 999999999A",
                                        },
                                    },
                                }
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
            assert variables["uuid"] == "order-exact-139112200"
            return 200, {"data": {"order": order_detail}}
        if op == "EtaForCustomerPortal":
            eta_calls.append(variables["uuid"])
            # Simulate optional ETA error -> must NOT fail the order!
            return 200, {"errors": [{"message": "ETA unavailable"}], "data": None}
        if op == "DocumentsByShipment":
            doc_calls.append(variables["uuid"])
            return 200, {
                "data": {
                    "shipmentV2": {
                        "documents": [
                            {
                                "uuid": "doc-1",
                                "fileName": "pod.pdf",
                                "fileType": "application/pdf",
                                "type": "PROOF_OF_DELIVERY",
                                "isDeleted": False,
                            }
                        ]
                    }
                }
            }
        raise AssertionError(f"Unexpected op: {op}")

    session = FakeTryPalletSession(graphql_handler=gql, authenticated=True)
    cfg = _make_carrier_config()
    carrier = DummyAirpCarrier(cfg, debug_dir=str(tmp_path))
    carrier.definition = carrier.definition.model_copy(
        update={"fetch_eta": True, "fetch_documents": True}
    )

    jobs = [
        _make_job("139112200", housebill="HB-1", config=cfg),
        # Second job resolves to the SAME order UUID -> tests in-chunk detail deduplication!
        _make_job("DFW 139112200", housebill="HB-2", config=cfg),
        _make_job("999999999", housebill="HB-3", config=cfg),
    ]

    batch: ScrapeBatchResult = asyncio.run(carrier.track_batch(FakeProvider(session), jobs))

    assert batch.first_error is None
    assert batch.outcomes["139112200"] == "found"
    assert batch.outcomes["DFW 139112200"] == "found"
    assert batch.outcomes["999999999"] == "not_found"

    # Detail + extras queried only ONCE despite two jobs resolving to the same order UUID
    assert detail_calls == ["order-exact-139112200"]
    assert eta_calls == ["ship-regular-1"]
    assert doc_calls == ["ship-regular-1"]

    # Map found payload -> TrackingResult -> 16-key TMS wire dict
    parsed = carrier.parse_response(batch.received["139112200"], jobs[0])
    assert parsed.delivered is True
    assert parsed.status == "DELIVERED"
    assert parsed.pod_name == "Jane Receiver"
    assert parsed.raw["documents"] and parsed.raw["documents"][0]["uuid"] == "doc-1"

    ctx = ActivityContext(outcome="found", ml_start=START, ml_end=END, ml_status=3, ml_log="ok")
    wire = carrier.build_activity_payload(jobs[0], parsed, ctx).to_wire_dict()
    assert set(wire.keys()) == EXPECTED_TMS_KEYS
    assert wire["podName"] == "Jane Receiver"
    assert wire["podDateTime"] is not None

    # Map not_found payload -> safe UNKNOWN TrackingResult (never raises in publish_batch)
    parsed_nf = carrier.parse_response(batch.received["999999999"], jobs[2])
    assert parsed_nf.status == "UNKNOWN"
    assert parsed_nf.delivered is False
    assert parsed_nf.events == []
