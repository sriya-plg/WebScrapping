"""Comprehensive verification of the chronological 5-category logging architecture."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from app.backend.client import ActivityPostResult, BackendUnavailable, HttpBackend
from app.browser.base import CapturedResponse
from app.carriers.registry import carrier_registry
from app.carriers.saia import SaiaCarrier
from app.core.publisher import publish_batch
from app.core.runner import Runner
from app.exceptions import ChallengeError
from app.logging_setup import (
    CATEGORY_API,
    CATEGORY_PRO_ENTRY,
    CATEGORY_SCRAPE,
    CATEGORY_TMS,
    CATEGORY_WEBSITE,
    ROUTINE_CATEGORIES,
    ConsoleFormatter,
    JsonFormatter,
    carrier_var,
    client_var,
    log_api,
    log_pro_entry,
    log_scrape,
    log_tms,
    log_website,
    register_secret,
    run_id_var,
)
from app.models import CarrierConfig, ScrapeBatchResult, ShipmentRef, TrackingJob
from app.settings import AppSettings, BackendSettings
from tests.carriers.conftest import MockProvider, MockSession


def _make_config(code: str = "SAI001", name: str = "Saia", bill_to: int = 134034) -> CarrierConfig:
    return CarrierConfig(
        id=1,
        carrierName=name,
        carrierCode=code,
        trackingUrl="https://carrier.example/track",
        billTo=bill_to,
        customerName="Calix",
        processingFrequency=0,
        isActive=True,
    )


def _make_job(housebill: str, pro: str, config: CarrierConfig | None = None) -> TrackingJob:
    cfg = config or _make_config()
    return TrackingJob(
        carrier=cfg,
        shipment=ShipmentRef(housebill=housebill, proNumber=pro, vendorId=cfg.carrier_code),
        search_by="proNumber",
        search_value=pro,
    )


def _assert_allowed_record(record: logging.LogRecord) -> None:
    cat = getattr(record, "category", None)
    is_lifecycle = bool(getattr(record, "lifecycle", False))
    assert (cat in ROUTINE_CATEGORIES) or is_lifecycle, f"unexpected log record: {record.getMessage()}"


def test_five_category_formatters_owasp_redaction_and_otel_fields(caplog):
    register_secret("super-secret-pass-99")
    run_id_var.set("run-fmt-1")
    client_var.set("Calix")
    carrier_var.set("NGT")

    with caplog.at_level(logging.INFO):
        log_website(
            carrier="NGT",
            url="https://carrier.example/login?token=secret-url-param",
            final_url="https://carrier.example/dashboard",
            http_status=200,
            duration_ms=145.2,
            attempt=1,
            status="SUCCESS",
        )
        log_api(
            method="POST",
            endpoint="https://api.carrier.example/graphql",
            carrier="NGT",
            ref="23710207",
            http_status=200,
            duration_ms=88.4,
            attempt=1,
            status="SUCCESS",
        )
        log_pro_entry(
            carrier="NGT",
            pros=["23710207"],
            entry_status="SUCCESS",
            submit_status="SUCCESS",
            attempt=1,
            duration_ms=210.0,
        )
        log_scrape(
            carrier="NGT",
            pro="23710207",
            housebill="HB100",
            outcome="FOUND",
            content={
                "tracking_status": "DELIVERED",
                "delivered": True,
                "origin": "DALLAS, TX",
                "destination": "AUSTIN, TX",
                "pod_name": "super-secret-pass-99",
                "events_count": 2,
            },
        )
        log_tms(
            carrier="NGT",
            housebill="HB100",
            pro="23710207",
            post_status="SUCCESS",
            http_status=200,
            duration_ms=41.0,
            ml_status=3,
            tracking_status="DELIVERED",
            events_count=2,
            response_summary="Bearer abc.def.ghi",
        )

    assert len(caplog.records) == 5
    categories = [getattr(r, "category", None) for r in caplog.records]
    assert categories == [
        CATEGORY_WEBSITE,
        CATEGORY_API,
        CATEGORY_PRO_ENTRY,
        CATEGORY_SCRAPE,
        CATEGORY_TMS,
    ]

    console_fmt = ConsoleFormatter()
    json_fmt = JsonFormatter()
    rendered = [console_fmt.format(r) for r in caplog.records]
    assert all("super-secret-pass-99" not in line for line in rendered)
    assert all("secret-url-param" not in line for line in rendered)
    assert all("abc.def.ghi" not in line for line in rendered)

    assert "[WEBSITE]" in rendered[0] and "access=SUCCESS" in rendered[0]
    assert "[API]" in rendered[1] and "method=POST" in rendered[1] and "duration_ms=88.4" in rendered[1]
    assert "[PRO ENTRY]" in rendered[2] and "attempt=1" in rendered[2]
    assert "[SCRAPE]" in rendered[3] and "outcome=FOUND" in rendered[3] and "scraped_content:" in rendered[3]
    assert "[TMS]" in rendered[4] and "post=SUCCESS" in rendered[4]

    parsed_json = [json.loads(json_fmt.format(r)) for r in caplog.records]
    assert all(p["trace_id"] == "run-fmt-1" for p in parsed_json)
    assert [p["category"] for p in parsed_json] == [
        CATEGORY_WEBSITE,
        CATEGORY_API,
        CATEGORY_PRO_ENTRY,
        CATEGORY_SCRAPE,
        CATEGORY_TMS,
    ]


def test_api_response_logged_only_when_debug_true_and_redacts_secrets(caplog, monkeypatch):
    payload = {
        "userName": "secret-user@example.com",
        "password": "secret-password",
        "tracking": {"pro": "1848730267", "status": "Delivered"},
    }

    monkeypatch.delenv("DEBUG", raising=False)
    monkeypatch.delenv("SCRAPER_DEBUG", raising=False)
    with caplog.at_level(logging.INFO):
        log_api(
            method="POST",
            endpoint="https://api.example/track",
            carrier="ESTES",
            ref="1848730267",
            http_status=200,
            duration_ms=45.0,
            attempt=1,
            status="SUCCESS",
            response_body=payload,
        )
    assert "api_response:" not in caplog.text

    caplog.clear()
    monkeypatch.setenv("DEBUG", "true")
    with caplog.at_level(logging.INFO):
        log_api(
            method="POST",
            endpoint="https://api.example/track",
            carrier="ESTES",
            ref="1848730267",
            http_status=200,
            duration_ms=45.0,
            attempt=1,
            status="SUCCESS",
            response_body=payload,
        )
    assert "api_response:" in caplog.text
    assert '"pro": "1848730267"' in caplog.text
    assert "secret-user@example.com" not in caplog.text
    assert "secret-password" not in caplog.text


@pytest.mark.asyncio
async def test_backend_api_logs_distinguish_timeout_network_and_api_errors(caplog, monkeypatch):
    monkeypatch.delenv("CARRIER_CREDENTIALS_KEY", raising=False)
    backend = HttpBackend(
        BackendSettings(base_url="https://tms.example", retry_attempts=1, timeout_seconds=5)
    )

    async def timeout_req(*args, **kwargs):
        raise httpx.ReadTimeout("read timed out")

    monkeypatch.setattr(backend.http, "request", timeout_req)
    with caplog.at_level(logging.INFO):
        with pytest.raises(BackendUnavailable):
            await backend.get_carrier_configs()
    assert caplog.records[-1].category == CATEGORY_API
    assert caplog.records[-1].fields["failure_kind"] == "timeout"

    caplog.clear()

    async def net_req(*args, **kwargs):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(backend.http, "request", net_req)
    with caplog.at_level(logging.INFO):
        with pytest.raises(BackendUnavailable):
            await backend.get_shipments(134034, "SAI001")
    assert caplog.records[-1].category == CATEGORY_API
    assert caplog.records[-1].fields["failure_kind"] == "network_error"
    assert caplog.records[-1].fields["carrier"] == "SAI001"

    caplog.clear()

    async def reject_post(*args, **kwargs):
        return httpx.Response(
            200,
            json={"isSuccess": False, "error": "invalid housebill"},
            request=httpx.Request("POST", "https://tms.example/api/Carrier/AddCarrierActivity"),
        )

    monkeypatch.setattr(backend.http_activity, "post", reject_post)
    with caplog.at_level(logging.INFO):
        post_res = await backend.add_carrier_activity(
            {"carrierCode": "SAI001", "proNumber": "18486844631", "housebill": "HB1"}
        )
    assert post_res.ok is False
    assert caplog.records[-1].category == CATEGORY_API
    assert caplog.records[-1].fields["failure_kind"] == "api_error"
    assert caplog.records[-1].fields["http_status"] == 200
    await backend.close()


def test_publisher_concise_results_no_raw_json_and_carrier_error_summary(caplog):
    jobs = [
        _make_job("HB1", "18486844631"),
        _make_job("HB2", "22222222222"),
        _make_job("HB3", "33333333333"),
        _make_job("HB4", "44444444444"),
        _make_job("HB5", "55555555555"),
    ]
    carrier = SaiaCarrier(runtime_config=jobs[0].carrier)

    saia_found = {
        "proNumber": "18486844631",
        "currentStatus": "Delivered",
        "pickupDate": "2026-10-01",
        "deliveryDate": "2026-10-03",
        "originCity": "DALLAS",
        "originState": "TX",
        "destCity": "AUSTIN",
        "destState": "TX",
        "pieces": 2,
        "weight": 150,
        "details": [
            {
                "activityDateTime": "2026-10-03T10:00:00",
                "description": "Delivered",
                "city": "AUSTIN",
                "state": "TX",
            }
        ],
    }
    saia_not_found = {"proNumber": "22222222222", "message": "Shipment not found"}

    outcome = ScrapeBatchResult(
        requested=["18486844631", "22222222222", "33333333333", "44444444444", "55555555555"],
        received={"18486844631": saia_found, "22222222222": saia_not_found},
        outcomes={
            "18486844631": "found",
            "22222222222": "not_found",
            "33333333333": "missing",
            "44444444444": "error",
            "55555555555": "error",
        },
        summaries={
            "18486844631": {},
            "22222222222": {"error_message": "PRO not found"},
            "33333333333": {"error_message": "response timeout"},
            "44444444444": {
                "error_type": "ChallengeError",
                "error_message": "captcha detected",
                "failed_step": "navigate",
            },
            "55555555555": {
                "error_type": "ChallengeError",
                "error_message": "captcha detected",
                "failed_step": "navigate",
            },
        },
        errors=[{"stage": "setup", "type": "ChallengeError", "message": "captcha detected"}],
        missing=["33333333333", "44444444444", "55555555555"],
    )

    class MixedBackend:
        def __init__(self):
            self.calls = []

        async def add_carrier_activity(self, payload):
            self.calls.append(payload)
            if payload["housebill"] == "HB2":
                return ActivityPostResult(
                    ok=False, status_code=400, body={"isSuccess": False}, error_message="bad pro"
                )
            if payload["housebill"] == "HB3":
                raise RuntimeError("backend connection reset")
            return ActivityPostResult(ok=True, status_code=200, body={"isSuccess": True})

    class Settings:
        dry_run = False
        post_errors_to_tms = False

    backend = MixedBackend()
    with caplog.at_level(logging.INFO):
        stats = asyncio.run(publish_batch(Settings(), backend, carrier, jobs, "run-mix", outcome))

    assert stats["posted"] == 1
    assert stats["skipped"] == 2
    assert stats["failed"] == 2

    scrape_records = [r for r in caplog.records if getattr(r, "category", None) == CATEGORY_SCRAPE]
    tms_records = [r for r in caplog.records if getattr(r, "category", None) == CATEGORY_TMS]
    # HB4 and HB5 share the same carrier-level failure and are summarized once!
    assert len(scrape_records) == 4
    assert len(tms_records) == 4
    for r in caplog.records:
        _assert_allowed_record(r)

    assert "scraped_content:" in caplog.text
    assert caplog.text.count("tms_payload:") == 3
    assert "raw_response" not in caplog.text

    summary_scrape = scrape_records[-1]
    assert summary_scrape.fields["count"] == 2
    assert summary_scrape.fields["affected"] == ["HB4:44444444444", "HB5:55555555555"]


@pytest.mark.asyncio
async def test_track_batch_website_failure_and_response_capture_failure(caplog, monkeypatch):
    cfg = _make_config()
    carrier = SaiaCarrier(runtime_config=cfg)
    jobs = [_make_job("HB1", "11122233344", cfg)]

    session = MockSession()

    async def failing_goto(url):
        raise TimeoutError("navigation timed out after 30000ms")

    session.goto = failing_goto  # type: ignore[method-assign]

    with caplog.at_level(logging.INFO):
        result = await carrier.track_batch(MockProvider(session), jobs)

    assert result.errors
    assert [r.category for r in caplog.records] == [CATEGORY_WEBSITE, CATEGORY_PRO_ENTRY]
    assert caplog.records[0].fields["status"] == "FAILED"
    assert caplog.records[0].fields["failure_kind"] == "timeout"
    assert caplog.records[1].fields["entry_status"] == "NOT_ATTEMPTED"

    # Now test response capture failure (PRO entered and submitted, but Playwright captured no API JSON).
    caplog.clear()
    cfg2 = _make_config(code="ESTES", name="Estes", bill_to=134034)
    estes = carrier_registry.create(cfg2)
    assert estes is not None

    async def ok_open(self, sess, tracking_url, secrets):
        log_website(
            carrier=self.code,
            url=tracking_url,
            final_url=tracking_url,
            http_status=200,
            duration_ms=50.0,
            status="SUCCESS",
        )

    async def capture_miss(self, sess, chunk, res):
        exc = TimeoutError("no tracking JSON response matched the configured URL pattern")
        exc.failed_step = "wait for API response"  # type: ignore[attr-defined]
        raise exc

    monkeypatch.setattr(estes.__class__, "_open_tracking_page", ok_open)
    monkeypatch.setattr(estes.__class__, "scrape_chunk", capture_miss)

    with caplog.at_level(logging.INFO):
        await estes.track_batch(MockProvider(MockSession()), [_make_job("HB2", "1111111111", cfg2)])

    assert [r.category for r in caplog.records] == [
        CATEGORY_WEBSITE,
        CATEGORY_PRO_ENTRY,
        CATEGORY_API,
    ]
    assert caplog.records[1].fields["entry_status"] == "SUCCESS"
    assert caplog.records[1].fields["submit_status"] == "SUCCESS"
    assert caplog.records[2].fields["failure_kind"] == "response_capture_failure"
    assert caplog.records[2].fields["endpoint"] != "("


@pytest.mark.asyncio
async def test_track_batch_pro_entry_vs_submit_failure_and_retry_recovery(caplog, monkeypatch):
    cfg = _make_config(code="ESTES", name="Estes", bill_to=134034)
    carrier = carrier_registry.create(cfg)
    assert carrier is not None
    jobs = [_make_job("HB1", "1111111111", cfg), _make_job("HB2", "2222222222", cfg)]

    async def ok_open(self, sess, tracking_url, secrets):
        return None

    monkeypatch.setattr(carrier.__class__, "_open_tracking_page", ok_open)

    async def fail_then_recover(self, sess, chunk, res):
        if len(chunk) == 2:
            raise ChallengeError("transient block on batch")
        pro = chunk[0].search_value
        res.received[pro] = {"proNumber": pro, "status": "Delivered"}
        res.outcomes[pro] = "found"
        self.record_api_response(
            CapturedResponse(
                url="https://api.estes-express.com/history",
                status=200,
                json=res.received[pro],
                method="GET",
                duration_ms=75.0,
            ),
            pro,
        )

    monkeypatch.setattr(carrier.__class__, "scrape_chunk", fail_then_recover)
    with caplog.at_level(logging.INFO):
        outcome = await carrier.track_batch(MockProvider(MockSession()), jobs)

    assert len(outcome.received) == 2
    assert outcome.errors == []
    assert any(getattr(r, "category", None) == CATEGORY_API for r in caplog.records)
    for r in caplog.records:
        _assert_allowed_record(r)


@pytest.mark.asyncio
async def test_chronological_workflow_and_run_summary_with_concurrent_carriers(tmp_path, caplog):
    cfg1 = _make_config(code="SAI001", name="Saia", bill_to=100)
    cfg2 = _make_config(code="SAI001", name="Saia", bill_to=200)
    cfg2.customer_name = "OtherClient"

    class MockBackend:
        def __init__(self):
            self.posts = []

        async def get_carrier_configs(self):
            log_api(
                method="GET",
                endpoint="/api/Carrier/GetCarrierConfigurationDetails",
                carrier="-",
                ref="configs",
                http_status=200,
                duration_ms=10.0,
                attempt=1,
                status="SUCCESS",
            )
            return [cfg1, cfg2]

        async def get_shipments(self, bill_to, carrier_code):
            log_api(
                method="POST",
                endpoint="/api/Carrier/GetCarrierShipmentDetails",
                carrier=carrier_code,
                ref=f"billTo={bill_to}",
                http_status=200,
                duration_ms=12.0,
                attempt=1,
                status="SUCCESS",
            )
            return [
                ShipmentRef(
                    housebill=f"HB-{bill_to}",
                    proNumber=f"111000{bill_to}",
                    vendorId=carrier_code,
                )
            ]

        async def add_carrier_activity(self, payload):
            self.posts.append(payload)
            log_api(
                method="POST",
                endpoint="/api/Carrier/AddCarrierActivity",
                carrier=payload["carrierCode"],
                ref=payload["proNumber"],
                http_status=200,
                duration_ms=15.0,
                attempt=1,
                status="SUCCESS",
            )
            return ActivityPostResult(
                ok=True, status_code=200, body={"isSuccess": True}, duration_ms=15.0
            )

    async def fake_track_batch(self, provider, jobs):
        pro = jobs[0].search_value
        log_website(
            carrier=self.code,
            url="https://carrier.example",
            final_url="https://carrier.example",
            http_status=200,
            duration_ms=80.0,
            status="SUCCESS",
        )
        log_pro_entry(
            carrier=self.code,
            pros=[pro],
            entry_status="SUCCESS",
            submit_status="SUCCESS",
            attempt=1,
            duration_ms=50.0,
        )
        log_api(
            method="POST",
            endpoint="https://carrier.example/api/track",
            carrier=self.code,
            ref=pro,
            http_status=200,
            duration_ms=40.0,
            attempt=1,
            status="SUCCESS",
        )
        return ScrapeBatchResult(
            requested=[pro],
            received={pro: {"proNumber": pro, "currentStatus": "Delivered"}},
            outcomes={pro: "found"},
            summaries={pro: {}},
        )

    class FakeProvider:
        async def close(self):
            pass

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(SaiaCarrier, "track_batch", fake_track_batch)
    try:
        settings = AppSettings(
            logs_dir=str(tmp_path / "logs"),
            debug_dir=str(tmp_path / "debug"),
            browser_state_dir=str(tmp_path / "browser"),
            max_concurrent_carriers=2,
        )
        backend = MockBackend()
        services = SimpleNamespace(
            settings=settings,
            backend=backend,
            queue=None,
            provider_factory=lambda cfg, state_dir: FakeProvider(),
        )
        runner = Runner(services, carrier_registry)
        with caplog.at_level(logging.INFO):
            await runner.run_once(force=True)
    finally:
        monkeypatch.undo()

    assert len(backend.posts) == 2
    for r in caplog.records:
        _assert_allowed_record(r)

    events = [r.fields.get("event") for r in caplog.records if getattr(r, "lifecycle", False)]
    assert events == ["RUN STARTED", "CARRIER COMPLETED", "CARRIER COMPLETED", "RUN SUMMARY"]

    run_summary = caplog.records[-1]
    assert run_summary.fields["carriers_processed"] == 2
    assert run_summary.fields["shipments_total"] == 2
    assert run_summary.fields["found"] == 2
    assert run_summary.fields["failed"] == 0
    assert run_summary.fields["not_attempted"] == 0
    assert run_summary.fields["tms_submitted"] == 2

    log_lines = [
        line for line in runner.last_log_file.read_text(encoding="utf-8").splitlines() if " | " in line
    ]
    assert any("RUN STARTED" in line for line in log_lines)
    assert any("CARRIER COMPLETED" in line for line in log_lines)
    assert any("RUN SUMMARY" in line for line in log_lines)
    assert any("client=Calix carrier=SAIA" in line for line in log_lines)
    assert any("client=OtherClient carrier=SAIA" in line for line in log_lines)
