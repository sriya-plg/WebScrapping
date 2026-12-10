"""Unit, client, mapper, scraper, and workflow tests for Hubbard Express (HUBB, ID 577)."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.backend.client import ActivityPostResult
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
from app.core.publisher import publish_batch
from app.exceptions import ChallengeError
from app.logging_setup import ROUTINE_CATEGORIES, carrier_var, client_var, run_id_var
from app.models import CarrierConfig, ScrapeBatchResult, ShipmentRef, TrackingJob
from app.settings import AppSettings
from app.tms.payload import ActivityContext, CarrierActivityPayload
from tests.carriers.conftest import MockProvider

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


def _make_job(
    order_number: str = "12000763",
    *,
    shipment_bill_to: int | None = None,
    **config_overrides: Any,
) -> TrackingJob:
    cfg = _make_config(**config_overrides)
    return TrackingJob(
        carrier=cfg,
        shipment=ShipmentRef(
            billTo=shipment_bill_to,
            housebill="HB-HUBB-001",
            proNumber=order_number,
            vendorId=cfg.carrier_code,
        ),
        search_by="proNumber",
        search_value=order_number,
    )


class _FakeAPIResponse:
    def __init__(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._body = body
        self.headers = headers or {"content-type": "application/json"}

    async def text(self) -> str:
        return self._body if isinstance(self._body, str) else json.dumps(self._body)

    async def json(self) -> Any:
        return json.loads(self._body) if isinstance(self._body, str) else self._body


class _FakePageRequest:
    def __init__(self, handler) -> None:
        self._handler = handler

    async def post(self, url: str, *, data: Any = None, headers: dict[str, str] | None = None, timeout: float = 0):
        return self._handler(url, data, headers or {})


class _FakePage:
    def __init__(self, request_handler) -> None:
        self.request = _FakePageRequest(request_handler)

    async def title(self) -> str:
        return "Hubbard Express"

    async def inner_text(self, _selector: str) -> str:
        return ""


class _FakeBrowserSession(BrowserSession):
    """Minimal BrowserSession stub for UI capture and browser-request API testing."""

    def __init__(
        self,
        *,
        responses: list[CapturedResponse] | None = None,
        request_handler=None,
        blocked: bool = False,
        captcha_visible: bool = False,
    ) -> None:
        self._responses = responses or []
        self._blocked = blocked
        self._captcha_visible = captcha_visible
        self.filled: dict[str, str] = {}
        self.clicked: list[str] = []
        self.page = _FakePage(request_handler) if request_handler is not None else None

    def current_url(self) -> str:
        return "https://portal.e-courier.com/tracking?tenantId=RJe5ZE7vGxtpGSsil1Z58"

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


def test_hubbard_registered_by_code_aliases_and_id():
    for ident in ("HUBB", "hubb", "HUBBARD", "HUBBARD_EXPRESS", "577"):
        assert carrier_registry.resolve_class(ident) is HubbardExpressCarrier

    carrier = carrier_registry.create(_make_config())
    assert isinstance(carrier, HubbardExpressCarrier)
    assert carrier.code == "HUBB"
    assert carrier.definition.carrier_id == 577
    assert carrier.definition.name == "Hubbard Express Air Freight"
    assert not hasattr(HUBBARD_EXPRESS_CONFIG, "tracking_url")
    assert not hasattr(HUBBARD_EXPRESS_CONFIG, "bill_to")
    assert not hasattr(HUBBARD_EXPRESS_CONFIG, "password")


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
async def test_client_validation_and_resilience_errors():
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})))
    async with HubbardExpressClient(http_client=http) as client:
        with pytest.raises(HubbardZipRequiredError, match="Destination ZIP code is required"):
            await client.guest_search_order("12000763", None)
        with pytest.raises(HubbardOrderNumberRequiredError):
            await client.guest_search_order("", "75201")
        with pytest.raises(HubbardValidationError, match="Invalid destination ZIP"):
            await client.guest_search_order("12000763", "NOTAZIP")

    fixture_nf = _load_fixture("hubbard_not_found.json")
    http_nf = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=fixture_nf)))
    async with HubbardExpressClient(http_client=http_nf) as client:
        nf = await client.guest_search_order("INVALID999999", "77001")
    assert HubbardExpressCarrier(runtime_config=_make_config()).classify_raw(nf)[0] == "not_found"

    cfg_1 = HUBBARD_EXPRESS_CONFIG.model_copy(update={"http_retries": 1})
    async with HubbardExpressClient(
        config=cfg_1,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: (_ for _ in ()).throw(httpx.ReadTimeout("timeout")))
        ),
    ) as client:
        with pytest.raises(HubbardTimeoutError):
            await client.guest_search_order("12000763", "75201")

    async with HubbardExpressClient(
        config=cfg_1,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: (_ for _ in ()).throw(httpx.ConnectError("dns")))
        ),
    ) as client:
        with pytest.raises(HubbardNetworkError):
            await client.guest_search_order("12000763", "75201")

    async with HubbardExpressClient(
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(
                    403,
                    headers={"cf-mitigated": "challenge"},
                    text="<title>Just a moment...</title>",
                )
            )
        )
    ) as client:
        with pytest.raises(HubbardChallengeError) as exc_info:
            await client.guest_search_order("12000763", "75201")
        assert isinstance(exc_info.value, ChallengeError)

    async with HubbardExpressClient(
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(200, json={"Status": "-99", "StatusDescription": "Authentication required"})
            )
        )
    ) as client:
        with pytest.raises(HubbardAuthError, match="Authentication required"):
            await client.guest_search_order("12000763", "75201")


@pytest.mark.asyncio
async def test_client_session_expiry_reauthenticates_once():
    fixture = _load_fixture("hubbard_order_delivered.json")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.rsplit("/", 1)[-1]
        calls.append(endpoint)
        if endpoint == "SearchOrders" and request.headers.get("userguid") == "EXPIRED-GUID":
            return httpx.Response(200, json={"Status": "-99", "StatusDescription": "Session has expired"})
        if endpoint == "Login":
            return httpx.Response(200, json={"Status": "0", "UserGUID": "FRESH-GUID-123", "CustomerID": "CUST-42"})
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


@pytest.mark.asyncio
async def test_scraper_uses_backend_decrypted_credentials_selects_best_leg_and_logs_five_categories(
    tmp_path, caplog
):
    search_raw = _load_fixture("hubbard_search_orders_12000763.json")
    detail_raw = _load_fixture("hubbard_get_json_order_540537.json")
    seen_calls: list[tuple[str, Any]] = []

    def req_handler(url: str, data: Any, headers: dict[str, str]) -> _FakeAPIResponse:
        endpoint = url.rsplit("/", 1)[-1]
        seen_calls.append((endpoint, data))
        if endpoint == "Login":
            assert data == {"UserName": "hubb-user", "Password": "des-decrypted-password"}
            return _FakeAPIResponse(200, {"Status": "0", "UserGUID": "GUID-LIVE-999", "CustomerID": "42"})
        if endpoint == "SearchOrders":
            assert headers.get("userguid") == "GUID-LIVE-999"
            return _FakeAPIResponse(200, search_raw)
        if endpoint == "GetJsonOrder":
            # Must pick final delivery leg Order #540537 via _select_best_order_from_list
            assert data == {"OrderID": "540537"}
            return _FakeAPIResponse(200, detail_raw)
        raise AssertionError(f"Unexpected endpoint: {url}")

    job = _make_job(
        "12000763",
        userName="hubb-user",
        password="des-decrypted-password",
    )
    carrier = HubbardExpressCarrier(runtime_config=job.carrier, debug_dir=str(tmp_path))
    carrier.definition = HUBBARD_EXPRESS_CONFIG.model_copy(
        update={"landing_settle_s": 0.0, "inter_pro_delay_s": 0.0, "inter_batch_delay_s": 0.0}
    )
    session = _FakeBrowserSession(request_handler=req_handler)

    with caplog.at_level(logging.INFO):
        run_id_var.set("hubb-auth-run")
        client_var.set("Calix")
        carrier_var.set("HUBB")
        batch = await carrier.track_batch(MockProvider(session), [job])

    assert [c[0] for c in seen_calls] == ["Login", "SearchOrders", "GetJsonOrder"]
    assert batch.first_error is None
    assert batch.outcomes["12000763"] == "found"

    parsed = carrier.parse_response(batch.received["12000763"], job)
    assert parsed.status == "DELIVERED"
    assert parsed.pod_name == "Alyssa Verrell"

    for record in caplog.records:
        if record.name.startswith("tracker"):
            cat = getattr(record, "category", None)
            if cat is not None:
                assert cat in ROUTINE_CATEGORIES
        msg = record.getMessage()
        assert "des-decrypted-password" not in msg
        assert "GUID-LIVE-999" not in msg


def test_mapper_delivered_incomplete_and_bill_to_zero():
    raw = _load_fixture("hubbard_order_delivered.json")
    job = _make_job("12000763", billTo=0, shipment_bill_to=998877)
    carrier = HubbardExpressCarrier(runtime_config=job.carrier)

    result = parse_hubbard_response(raw, job)
    assert result.carrier_code == "HUBB"
    assert result.bill_to == "998877"
    assert result.status == "DELIVERED"
    assert result.delivered is True
    assert result.origin == "Houston, TX 77032"
    assert result.destination == "Dallas, TX 75201"
    assert result.pod_name == "J. MARTINEZ"
    assert result.pod_datetime == "2026-12-02T11:42:00"
    assert len(result.events) >= 5

    std = to_standardized_shipment_dict(result)
    assert std["carrier_id"] == 577
    assert std["order_number"] == "12000763"

    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
    ctx = ActivityContext(outcome="found", ml_start=now, ml_end=now, ml_status=3, ml_log="ok")
    wire = carrier.build_activity_payload(job, result, ctx).to_wire_dict()
    assert wire["billTo"] == 998877
    assert wire["carrierCode"] == "HUBB"
    assert wire["podDateTime"] == "2026-12-02T11:42:00Z"

    incomplete = parse_hubbard_response(_load_fixture("hubbard_order_incomplete.json"), _make_job("12000999"))
    assert incomplete.status == "IN_TRANSIT"
    assert incomplete.delivered is False
    assert incomplete.delivery_date is None
    assert incomplete.pod_datetime is None


def test_destination_zip_and_backend_des_credential_resolution(monkeypatch: pytest.MonkeyPatch):
    import base64
    from Crypto.Cipher import DES
    from Crypto.Util.Padding import pad
    from app.backend.credentials import DesCredentialResolver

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

    # Ignore any .env/env credential vars and use backend-decrypted credentials only
    monkeypatch.setenv("HUBB_USERNAME", "env-user-ignored")
    monkeypatch.setenv("HUBB_PASSWORD", "env-pass-ignored")
    assert resolve_credentials(_make_config()) is None

    # Simulate .NET EncryptDES -> backend/credentials.py DesCredentialResolver -> CarrierConfig
    secret_key = "testkey8"
    key_bytes = secret_key.ljust(8)[:8].encode("utf-8")
    cipher = DES.new(key_bytes, DES.MODE_CBC, iv=key_bytes)
    enc_pwd = base64.b64encode(cipher.encrypt(pad(b"real-portal-pass", DES.block_size))).decode("ascii")
    decrypted_pwd = DesCredentialResolver(key=secret_key).decrypt(enc_pwd)

    cfg_with_creds = _make_config(userName="backend_user", password=decrypted_pwd)
    creds = resolve_credentials(cfg_with_creds)
    assert creds is not None
    assert creds.username == "backend_user"
    assert creds.password == "real-portal-pass"
    assert creds.source == "backend"
    assert "real-portal-pass" not in repr(creds)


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

    posted_payloads: list[dict[str, Any]] = []

    class _FakeBackend:
        async def add_carrier_activity(self, payload: dict[str, Any]):
            posted_payloads.append(payload)
            return ActivityPostResult(ok=True, status_code=200, body={"isSuccess": True})

    stats = await publish_batch(
        AppSettings(dry_run=False),
        _FakeBackend(),
        carrier,
        [job],
        "run-hubb-test",
        batch,
    )
    assert stats == {"posted": 1, "skipped": 0, "failed": 0}
    assert posted_payloads[0]["carrierCode"] == "HUBB"
    assert posted_payloads[0]["mlStatus"] == 3
    assert posted_payloads[0]["podName"] == "J. MARTINEZ"


@pytest.mark.asyncio
async def test_scraper_escalates_recaptcha_modal_and_parses_live_12000763(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HUBB_ZIP_12000763", "75201")
    job = _make_job("12000763")
    carrier = HubbardExpressCarrier(runtime_config=job.carrier)

    with pytest.raises(HubbardChallengeError):
        await carrier.scrape_chunk(_FakeBrowserSession(captcha_visible=True), [job], ScrapeBatchResult(requested=["12000763"]))

    search_raw = _load_fixture("hubbard_search_orders_12000763.json")
    detail_raw = _load_fixture("hubbard_get_json_order_540537.json")
    result = parse_hubbard_response({"search": search_raw, "detail": detail_raw}, job)
    assert result.reference == "12000763"
    assert result.ref_type == "HAWB"
    assert result.status == "DELIVERED"
    assert result.pod_name == "Alyssa Verrell"
    assert result.pickup_date == "2026-11-13T08:09:04-06:00"
    assert result.pod_datetime == "2026-11-13T11:09:23-06:00"

    wire = carrier.build_activity_payload(
        job,
        result,
        ActivityContext(
            outcome="found",
            ml_start=datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc),
            ml_end=datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc),
            ml_status=3,
            ml_log="ok",
        ),
    ).to_wire_dict()
    assert wire["podDateTime"] == "2026-11-13T17:09:23Z"
    assert wire["pieces"] == 1
    assert wire["serviceLevel"] == "BTRegular"
