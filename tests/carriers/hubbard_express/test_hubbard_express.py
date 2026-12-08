"""Unit, client, mapper, scraper, and workflow tests for Hubbard Express (HUBB, ID 577)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.browser.base import BrowserSession, CapturedResponse
from app.carriers.hubbard_express import (
    HUBBARD_CARRIER_CODE,
    HUBBARD_CARRIER_ID,
    HUBBARD_CARRIER_NAME,
    HUBBARD_EXPRESS_CONFIG,
    HubbardAuthError,
    HubbardChallengeError,
    HubbardCredentials,
    HubbardExpressCarrier,
    HubbardExpressClient,
    HubbardNetworkError,
    HubbardOrderNumberRequiredError,
    HubbardSessionTokens,
    HubbardTimeoutError,
    HubbardValidationError,
    HubbardZipRequiredError,
    parse_hubbard_response,
    resolve_credentials,
    resolve_destination_zip,
    to_standardized_shipment_dict,
)
from app.carriers.registry import carrier_registry
from app.core.exceptions import ChallengeError
from app.core.publisher import publish_batch
from app.models import CarrierConfig, ScrapeBatchResult, ShipmentRef, TrackingJob
from app.settings import AppSettings
from app.tms.payload import ActivityContext, CarrierActivityPayload

FIXTURES = Path(__file__).parent / "fixtures"


def _load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _make_config(**overrides: Any) -> CarrierConfig:
    data = {
        "id": HUBBARD_CARRIER_ID,
        "carrierName": HUBBARD_CARRIER_NAME,
        "carrierCode": HUBBARD_CARRIER_CODE,
        "trackingUrl": "https://hubbardexpress.e-courier.com/hubbardexpress/portal",
        "billTo": 134034,
        "customerName": "Calix",
        "isActive": True,
    }
    data.update(overrides)
    return CarrierConfig(**data)


def _make_job(order_number: str = "12000763", **config_overrides: Any) -> TrackingJob:
    cfg = _make_config(**config_overrides)
    return TrackingJob(
        carrier=cfg,
        shipment=ShipmentRef(
            housebill="HB-HUBB-001",
            proNumber=order_number,
            vendorId=cfg.carrier_code,
        ),
        search_by="proNumber",
        search_value=order_number,
    )


class _FakeBrowserSession(BrowserSession):
    """Minimal BrowserSession stub for testing UI guest tracking capture."""

    def __init__(
        self,
        *,
        responses: list[CapturedResponse] | None = None,
        blocked: bool = False,
        captcha_visible: bool = False,
    ) -> None:
        self._responses = responses or []
        self._blocked = blocked
        self._captcha_visible = captcha_visible
        self.filled: dict[str, str] = {}
        self.clicked: list[str] = []

    async def goto(self, url: str) -> None:
        return None

    async def fill(self, selector: str, value: str, human: bool = True, frame: str | None = None) -> None:
        self.filled[selector] = value

    async def click(self, selector: str, frame: str | None = None, force: bool = False) -> None:
        self.clicked.append(selector)

    async def press(self, selector: str, key: str, frame: str | None = None) -> None:
        return None

    async def select_option(self, selector: str, value: str, frame: str | None = None) -> None:
        return None

    async def wait_for_selector(self, selector: str, timeout_s: float = 20, frame: str | None = None) -> bool:
        return True

    async def is_visible(self, selector: str, frame: str | None = None) -> bool:
        if "captcha" in selector:
            return self._captcha_visible
        return True

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        return None

    async def discover_search_box(self) -> dict | None:
        return None

    async def capture_all(self, action, timeout_s: float = 30, settle_s: float = 1.0, until=None):
        await action()
        return list(self._responses)

    async def looks_blocked(self, markers: list[str] | None = None) -> bool:
        return self._blocked

    async def save_state(self) -> None:
        return None

    async def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 1. Registry & Config
# ---------------------------------------------------------------------------


def test_hubbard_registered_by_code_aliases_and_id():
    for ident in ("HUBB", "hubb", "HUBBARD", "HUBBARD_EXPRESS", "577"):
        assert carrier_registry.resolve_class(ident) is HubbardExpressCarrier

    carrier = carrier_registry.create(_make_config())
    assert isinstance(carrier, HubbardExpressCarrier)
    assert carrier.code == "HUBB"
    assert carrier.definition.carrier_id == 577
    assert carrier.definition.name == "Hubbard Express Air Freight"


# ---------------------------------------------------------------------------
# 2. Client Validation: Order Number & Destination ZIP
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_valid_order_number_with_zip():
    fixture = _load_fixture("hubbard_order_delivered.json")
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, json=fixture)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with HubbardExpressClient(http_client=http) as client:
        data = await client.guest_search_order("12000763", "75201")

    assert data["Total"] == 1
    assert data["Results"][0]["OrderNumber"] == "12000763"
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.method == "POST"
    assert req.url.path.endswith("/ecJsonCustomerPortal.asmx/GuestSearchOrders")
    assert json.loads(req.content) == {
        "OrderNumber": "12000763",
        "ZipCode": "75201",
        "Page": 1,
        "PageSize": 10,
        "FilterAuth": False,
    }


@pytest.mark.asyncio
async def test_client_valid_order_without_zip_raises_zip_required_in_guest_mode():
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})))
    async with HubbardExpressClient(http_client=http) as client:
        with pytest.raises(HubbardZipRequiredError, match="Destination ZIP code is required"):
            await client.guest_search_order("12000763", None)
        with pytest.raises(HubbardZipRequiredError):
            await client.guest_search_order("12000763", "   ")


@pytest.mark.asyncio
async def test_client_order_only_allowed_when_require_zip_false():
    fixture = _load_fixture("hubbard_not_found.json")
    seen_body: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_body.update(json.loads(request.content))
        return httpx.Response(200, json=fixture)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with HubbardExpressClient(http_client=http) as client:
        data = await client.guest_search_order("12000763", "", require_zip=False)

    assert seen_body["OrderNumber"] == "12000763"
    assert seen_body["ZipCode"] == ""
    assert data["Results"] == []


@pytest.mark.asyncio
async def test_client_missing_order_number_raises():
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})))
    async with HubbardExpressClient(http_client=http) as client:
        with pytest.raises(HubbardOrderNumberRequiredError):
            await client.guest_search_order("", "75201")
        with pytest.raises(HubbardOrderNumberRequiredError):
            await client.guest_search_order("   ", "75201")


@pytest.mark.asyncio
async def test_client_invalid_zip_code_format_raises():
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})))
    async with HubbardExpressClient(http_client=http) as client:
        with pytest.raises(HubbardValidationError, match="Invalid destination ZIP"):
            await client.guest_search_order("12000763", "NOTAZIP")
        with pytest.raises(HubbardValidationError):
            await client.guest_search_order("12000763", "123")


@pytest.mark.asyncio
async def test_client_invalid_order_or_mismatched_zip_returns_not_found():
    fixture = _load_fixture("hubbard_not_found.json")
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=fixture)))
    async with HubbardExpressClient(http_client=http) as client:
        data = await client.guest_search_order("INVALID999999", "77001")

    carrier = HubbardExpressCarrier(runtime_config=_make_config())
    outcome, summary = carrier.classify_raw(data)
    assert outcome == "not_found"
    assert summary["data_count"] == 0
    assert summary["error_code"] == "-4"


# ---------------------------------------------------------------------------
# 3. Resilience: Timeout, Network Failure, Cloudflare, Auth & Session Expiry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_timeout_raises_hubbard_timeout():
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    cfg = HUBBARD_EXPRESS_CONFIG.model_copy(update={"http_retries": 1})
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with HubbardExpressClient(config=cfg, http_client=http) as client:
        with pytest.raises(HubbardTimeoutError):
            await client.guest_search_order("12000763", "75201")


@pytest.mark.asyncio
async def test_client_network_failure_raises_hubbard_network_error():
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("DNS lookup failed")

    cfg = HUBBARD_EXPRESS_CONFIG.model_copy(update={"http_retries": 1})
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with HubbardExpressClient(config=cfg, http_client=http) as client:
        with pytest.raises(HubbardNetworkError):
            await client.guest_search_order("12000763", "75201")


@pytest.mark.asyncio
async def test_client_cloudflare_challenge_raises_challenge_error():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={"cf-mitigated": "challenge", "content-type": "text/html"},
            text="<html><title>Just a moment...</title></html>",
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with HubbardExpressClient(http_client=http) as client:
        with pytest.raises(HubbardChallengeError) as exc_info:
            await client.guest_search_order("12000763", "75201")
    assert isinstance(exc_info.value, ChallengeError)


@pytest.mark.asyncio
async def test_client_auth_required_response_raises_auth_error():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"Status": "-99", "StatusDescription": "Authentication required"},
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with HubbardExpressClient(http_client=http) as client:
        with pytest.raises(HubbardAuthError, match="Authentication required"):
            await client.guest_search_order("12000763", "75201")


@pytest.mark.asyncio
async def test_client_http_401_raises_auth_error():
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(401, text="Unauthorized"))
    )
    async with HubbardExpressClient(http_client=http) as client:
        with pytest.raises(HubbardAuthError, match="401"):
            await client.guest_search_order("12000763", "75201")


@pytest.mark.asyncio
async def test_client_session_expiry_reauthenticates_once():
    fixture = _load_fixture("hubbard_order_delivered.json")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.rsplit("/", 1)[-1]
        calls.append(endpoint)
        if endpoint == "SearchOrders" and request.headers.get("userguid") == "EXPIRED-GUID":
            return httpx.Response(
                200,
                json={"Status": "-99", "StatusDescription": "Session has expired"},
            )
        if endpoint == "Login":
            return httpx.Response(
                200,
                json={"Status": "0", "UserGUID": "FRESH-GUID-123", "CustomerID": "CUST-42"},
            )
        assert request.headers.get("userguid") == "FRESH-GUID-123"
        return httpx.Response(200, json=fixture)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    creds = HubbardCredentials(username="user@example.com", password="super-secret-password")
    expired = HubbardSessionTokens(user_guid="EXPIRED-GUID", customer_id="CUST-42")
    async with HubbardExpressClient(http_client=http, session_tokens=expired) as client:
        data = await client.authenticated_search_order("12000763", credentials=creds)

    assert calls == ["SearchOrders", "Login", "SearchOrders"]
    assert data["Results"][0]["OrderNumber"] == "12000763"
    assert "super-secret-password" not in repr(creds)
    assert "EXPIRED-GUID" not in repr(expired)


# ---------------------------------------------------------------------------
# 4. Mapper: Multi-Event Delivered Shipment & Incomplete Shipment
# ---------------------------------------------------------------------------


def test_mapper_delivered_multi_event_shipment_and_tms_payload():
    raw = _load_fixture("hubbard_order_delivered.json")
    job = _make_job("12000763")
    carrier = HubbardExpressCarrier(runtime_config=job.carrier)

    result = parse_hubbard_response(raw, job)
    assert result.reference == "12000763"
    assert result.carrier_code == "HUBB"
    assert result.status == "DELIVERED"
    assert result.delivered is True
    assert result.origin == "Houston, TX 77032"
    assert result.destination == "Dallas, TX 75201"
    assert result.pickup_date == "2026-12-01T14:15:00"
    assert result.delivery_date == "2026-12-02T11:42:00"
    assert result.pod_name == "J. MARTINEZ"
    assert result.pod_datetime == "2026-12-02T11:42:00"
    assert result.pieces == 4
    assert result.weight == 185.5
    assert result.service_level == "Next Day Air"

    # Multiple events chronologically sorted
    assert len(result.events) >= 5
    timestamps = [ev.timestamp for ev in result.events if ev.timestamp]
    assert timestamps == sorted(timestamps)

    # Standardized JSON dict
    std = to_standardized_shipment_dict(result)
    assert std["carrier_code"] == "HUBB"
    assert std["carrier_id"] == 577
    assert std["carrier_name"] == "Hubbard Express Air Freight"
    assert std["order_number"] == "12000763"
    assert std["tracking_number"] == "12000763"
    assert std["shipment_status"] == "DELIVERED"
    assert std["origin"]["city"] == "Houston"
    assert std["destination"]["zip"] == "75201"
    assert len(std["tracking_events"]) == len(result.events)

    # Validated 16-key TMS AddCarrierActivity payload
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
    ctx = ActivityContext(
        outcome="found",
        ml_start=now,
        ml_end=now,
        ml_status=3,
        ml_log="outcome=found; status=DELIVERED",
    )
    payload = carrier.build_activity_payload(job, result, ctx)
    assert isinstance(payload, CarrierActivityPayload)
    wire = payload.to_wire_dict()
    assert wire["carrierCode"] == "HUBB"
    assert wire["proNumber"] == "12000763"
    assert wire["podName"] == "J. MARTINEZ"
    assert wire["podDateTime"] == "2026-12-02T11:42:00Z"
    assert wire["pieces"] == 4
    assert len(wire["events"]) == len(result.events)


def test_mapper_incomplete_shipment_does_not_fabricate_delivery_or_pod():
    raw = _load_fixture("hubbard_order_incomplete.json")
    job = _make_job("12000999")
    carrier = HubbardExpressCarrier(runtime_config=job.carrier)

    result = parse_hubbard_response(raw, job)
    assert result.reference == "12000999"
    assert result.status == "IN_TRANSIT"
    assert result.delivered is False
    assert result.origin == "Houston, TX 77032"
    assert result.destination is None
    assert result.pickup_date is None
    assert result.delivery_date is None
    assert result.pod_name is None
    assert result.pod_datetime is None
    assert result.pieces is None
    assert result.events == []

    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
    ctx = ActivityContext(
        outcome="found",
        ml_start=now,
        ml_end=now,
        ml_status=3,
        ml_log="outcome=found; status=IN_TRANSIT",
    )
    wire = carrier.build_activity_payload(job, result, ctx).to_wire_dict()
    assert wire["podName"] == ""
    assert wire["podDateTime"] is None


# ---------------------------------------------------------------------------
# 5. Auth & ZIP Resolution Helpers
# ---------------------------------------------------------------------------


def test_destination_zip_resolution_precedence():
    env = {
        "HUBB_ZIP_12000763": "75201",
        "HUBB_DEST_ZIP_MAP": '{"12000763": "77001", "999": "10001"}',
        "HUBB_DEFAULT_DEST_ZIP": "90210",
    }
    assert resolve_destination_zip("12000763", explicit_zip="30301", env=env) == "30301"
    assert resolve_destination_zip("12000763", env=env) == "75201"
    assert resolve_destination_zip("999", env=env) == "10001"
    assert resolve_destination_zip("888", env=env) == "90210"
    assert resolve_destination_zip("888", env={}) is None


def test_credential_resolution_precedence():
    cfg_with_creds = _make_config(userName="backend_user", password="backend_secret_password")
    creds = resolve_credentials(cfg_with_creds, env={"HUBB_USERNAME": "u", "HUBB_PASSWORD": "p"})
    assert creds is not None
    assert creds.username == "backend_user"
    assert creds.source == "backend"

    creds_env = resolve_credentials(
        _make_config(),
        env={"HUBB_USERNAME": "env_user", "HUBB_PASSWORD": "env_secret_password"},
    )
    assert creds_env is not None
    assert creds_env.username == "env_user"
    assert creds_env.source == "env:HUBB_USERNAME"
    assert "env_secret_password" not in repr(creds_env)


# ---------------------------------------------------------------------------
# 6. Scraper & Application Publisher Workflow Integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scraper_guest_ui_flow_and_publish_batch(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HUBB_ZIP_12000763", "75201")
    fixture = _load_fixture("hubbard_order_delivered.json")
    job = _make_job("12000763")
    carrier = HubbardExpressCarrier(runtime_config=job.carrier)

    session = _FakeBrowserSession(
        responses=[
            CapturedResponse(
                url="https://hubbardexpress.e-courier.com/hubbardexpress/software/xml/ecJsonCustomerPortal.asmx/GuestSearchOrders",
                status=200,
                json=fixture,
            )
        ]
    )
    batch = ScrapeBatchResult(requested=[job.search_value])
    await carrier.scrape_chunk(session, [job], batch)

    assert batch.outcomes["12000763"] == "found"
    assert batch.received["12000763"]["Total"] == 1

    posted_payloads: list[dict[str, Any]] = []

    class _FakeBackend:
        async def add_carrier_activity(self, payload: dict[str, Any]):
            posted_payloads.append(payload)
            return {"ok": True, "status_code": 200, "body": {"isSuccess": True}}

    stats = await publish_batch(
        AppSettings(dry_run=False),
        _FakeBackend(),
        carrier,
        [job],
        "run-hubb-test",
        batch,
    )
    assert stats == {"posted": 1, "skipped": 0, "failed": 0}
    assert len(posted_payloads) == 1
    assert posted_payloads[0]["carrierCode"] == "HUBB"
    assert posted_payloads[0]["mlStatus"] == 3
    assert posted_payloads[0]["podName"] == "J. MARTINEZ"


@pytest.mark.asyncio
async def test_scraper_escalates_recaptcha_modal_as_challenge_error(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HUBB_ZIP_12000763", "75201")
    job = _make_job("12000763")
    carrier = HubbardExpressCarrier(runtime_config=job.carrier)
    session = _FakeBrowserSession(captcha_visible=True)
    batch = ScrapeBatchResult(requested=[job.search_value])

    with pytest.raises(HubbardChallengeError):
        await carrier.scrape_chunk(session, [job], batch)


# ---------------------------------------------------------------------------
# 7. Real Live-Captured e-Courier Payloads (HAWB 12000763 / Order #540537)
# ---------------------------------------------------------------------------


def test_real_live_captured_search_orders_and_get_json_order_12000763():
    """Verify exact mapping of the real live-captured SearchOrders + GetJsonOrder payloads."""
    search_raw = _load_fixture("hubbard_search_orders_12000763.json")
    detail_raw = _load_fixture("hubbard_get_json_order_540537.json")
    bundle = {"search": search_raw, "detail": detail_raw}

    job = _make_job("12000763")
    carrier = HubbardExpressCarrier(runtime_config=job.carrier)

    # Classification works for SearchOrders, GetJsonOrder, and combined bundle
    assert carrier.classify_raw(search_raw) == ("found", {"error_code": None, "error_message": None, "data_count": 3})
    assert carrier.classify_raw(detail_raw)[0] == "found"
    assert carrier.classify_raw(bundle)[0] == "found"

    # Full detail mapping (Order #540537 / HAWB 12000763)
    result = parse_hubbard_response(bundle, job)
    assert result.reference == "12000763"
    assert result.ref_type == "HAWB"
    assert result.carrier_code == "HUBB"
    assert result.status == "DELIVERED"
    assert result.delivered is True
    assert result.origin == "Grapevine, TX 76051"
    assert result.destination == "Irving, TX 75038"
    assert result.pod_name == "Alyssa Verrell"
    assert result.pieces == 1
    assert result.weight == 660.0
    assert result.service_level == "BTRegular"
    # Central Standard Time (Nov 13 is CST = -06:00)
    assert result.pickup_date == "2026-11-13T08:09:04-06:00"
    assert result.delivery_date == "2026-11-13T11:09:23-06:00"
    assert result.pod_datetime == "2026-11-13T11:09:23-06:00"

    # Chronological milestones extracted from Order + JobStops
    codes = [ev.code for ev in result.events]
    assert "CREATED" in codes
    assert "DISPATCHED" in codes
    assert "PICKUP_ARRIVED" in codes
    assert "PICKED_UP" in codes
    assert "DELIVERY_ARRIVED" in codes
    assert "DELIVERED" in codes
    timestamps = [ev.timestamp for ev in result.events if ev.timestamp]
    assert timestamps == sorted(timestamps)

    # Standardized JSON dict
    std = to_standardized_shipment_dict(result)
    assert std["carrier_code"] == "HUBB"
    assert std["carrier_id"] == 577
    assert std["order_number"] == "540537"
    assert std["shipment_status"] == "DELIVERED"
    assert std["origin"]["name"] == "Hubbard Express DFW"
    assert std["destination"]["name"] == "Verizon"
    assert std["destination"]["zip"] == "75038"

    # Validated 16-key TMS wire payload (UTC conversion from CST -06:00 -> +6h)
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
    ctx = ActivityContext(
        outcome="found",
        ml_start=now,
        ml_end=now,
        ml_status=3,
        ml_log="outcome=found; status=DELIVERED",
    )
    wire = carrier.build_activity_payload(job, result, ctx).to_wire_dict()
    assert wire["carrierCode"] == "HUBB"
    assert wire["proNumber"] == "12000763"
    assert wire["podName"] == "Alyssa Verrell"
    assert wire["podDateTime"] == "2026-11-13T17:09:23Z"
    assert wire["pieces"] == 1
    assert wire["serviceLevel"] == "BTRegular"
    assert len(wire["events"]) == len(result.events)


def test_real_live_captured_search_orders_selects_final_delivery_leg():
    """When SearchOrders returns 3 legs for HAWB 12000763, selects Order 540537 (latest LatestDT)."""
    search_raw = _load_fixture("hubbard_search_orders_12000763.json")
    job = _make_job("12000763")
    result = parse_hubbard_response(search_raw, job)
    assert result.status == "DELIVERED"
    assert result.delivered is True
    assert result.origin == "Grapevine, TX 76051"
    assert result.destination == "Irving, TX 75038"
    assert result.raw["_hubbard_extracted"]["order_number"] == "540537"

