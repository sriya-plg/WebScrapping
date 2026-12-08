"""Unit tests for the NGT (Cuda Cartage TMS) carrier plugin."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import SecretStr

from app.browser.base import CapturedResponse
from app.carriers.ngt import NGT_CONFIG, NgtCarrier
from app.carriers.registry import carrier_registry
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext, backend_ml_status
from tests.carriers.conftest import MockProvider, MockSession, make_carrier_config, make_jobs

FIXTURE = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "ngt_shipment_response.json").read_text(
        encoding="utf-8"
    )
)


class NgtMockSession(MockSession):
    def __init__(self, *, detail_responses=None, list_responses=None, not_found=False, **kwargs):
        super().__init__(**kwargs)
        self.detail_responses = detail_responses or []
        self.list_responses = list_responses or []
        self.not_found = not_found

    async def is_visible(self, selector: str, frame: str | None = None) -> bool:
        if selector == NGT_CONFIG.input_selector:
            return True
        if not self.not_found and 'a[href*="/shipment/"]' in selector:
            return True
        return await super().is_visible(selector, frame=frame)

    async def capture_all(self, action, timeout_s: float = 30, settle_s: float = 1, until=None):
        self.listener = True
        try:
            await action()
            return [*self.list_responses, *self.detail_responses]
        finally:
            self.listener = False


def test_registry_resolves_ngt_aliases():
    for code in ("NGT", "NGT0", "NGT0-BTM", "NGT2", "NGTLH"):
        cfg = CarrierConfig(id=7, carrierName=code, carrierCode=code, billTo=None, isActive=True)
        assert cfg.bill_to == 0
        carrier = carrier_registry.create(cfg)
        assert isinstance(carrier, NgtCarrier)
        assert carrier.code == "NGT"


@pytest.mark.asyncio
async def test_ngt_multiple_codes_share_scraper_and_preserve_tms_carrier_code(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from app.backend.client import ActivityPostResult
    from app.core.runner import Runner
    from app.settings import AppSettings

    configs = [
        make_carrier_config(carrier_code="NGT0", bill_to=134034, tracking_url="https://customer.cudacartagetms.com/login", processing_frequency=1439),
        make_carrier_config(carrier_code="NGT2", bill_to=134034, tracking_url="https://customer.cudacartagetms.com/login", processing_frequency=1439),
        make_carrier_config(carrier_code="NGTLH", bill_to=134034, tracking_url="https://customer.cudacartagetms.com/login", processing_frequency=1439),
    ]

    class MultiCodeBackend:
        def __init__(self):
            self.posted: list[dict] = []

        async def get_carrier_configs(self):
            return configs

        async def get_shipments(self, bill_to, carrier_code):
            return [
                ShipmentRef(housebill=f"HB-{carrier_code}", proNumber=f"REF-{carrier_code}", vendorId=carrier_code)
            ]

        async def add_carrier_activity(self, payload):
            self.posted.append(payload)
            return ActivityPostResult(ok=True, status_code=200, body={"isSuccess": True})

    async def fake_scrape_chunk(self, session, chunk, result):
        job = chunk[0]
        self.record_pro_response(job.search_value, FIXTURE, result)

    async def noop_open(self, session, tracking_url, secrets):
        return None

    monkeypatch.setattr(NgtCarrier, "_open_tracking_page", noop_open)
    monkeypatch.setattr(NgtCarrier, "scrape_chunk", fake_scrape_chunk)

    settings = AppSettings(
        logs_dir=str(tmp_path / "logs"),
        debug_dir=str(tmp_path / "debug"),
        browser_state_dir=str(tmp_path / "browser"),
    )
    backend = MultiCodeBackend()
    services = SimpleNamespace(
        settings=settings,
        backend=backend,
        queue=None,
        provider_factory=lambda _cfg, _state_dir: MockProvider(MockSession()),
    )
    runner = Runner(services, carrier_registry)

    result = await runner.run_once(force=True)
    assert {p["carrierCode"] for p in backend.posted} == {"NGT0", "NGT2", "NGTLH"}
    assert "Calix/NGT0" in result
    assert "Calix/NGT2" in result
    assert "Calix/NGTLH" in result

    # Filtering by a specific backend code (e.g. NGT2) runs only NGT2 without triggering NGT0 or NGTLH.
    backend.posted.clear()
    await runner.run_once(only={"NGT2"}, force=True)
    assert [p["carrierCode"] for p in backend.posted] == ["NGT2"]

    # Frequency gate is independent per backend carrierCode (NGT0/NGT2/NGTLH).
    runner._last_run.clear()
    backend.posted.clear()
    await runner.run_once(only={"NGT0"})
    assert [p["carrierCode"] for p in backend.posted] == ["NGT0"]
    assert runner._due(configs[0], NgtCarrier(runtime_config=configs[0]), force=False) is False
    assert runner._due(configs[1], NgtCarrier(runtime_config=configs[1]), force=False) is True
    assert runner._due(configs[2], NgtCarrier(runtime_config=configs[2]), force=False) is True


@pytest.mark.asyncio
async def test_ngt_ignores_list_graphql_and_captures_detail_graphql(tmp_path):
    gql_url = "https://api.cudacartagetms.com/graphql"
    list_resp = CapturedResponse(
        gql_url,
        200,
        {"data": {"shipments": {"data": [{"id": "abc", "referenceNumber": "23710207"}], "totalCount": 1}}},
    )
    detail_resp = CapturedResponse(gql_url, 200, FIXTURE)

    session = NgtMockSession(
        list_responses=[list_resp],
        detail_responses=[detail_resp],
        visible_selectors={"#email", "#password", 'button[type="submit"]'},
    )
    # Simulate login already completed / no credentials needed in unit test, or with credentials:
    carrier = NgtCarrier(debug_dir=str(tmp_path))
    carrier.definition = NGT_CONFIG.model_copy(
        update={
            "landing_settle_s": 0.0,
            "pre_submit_delay_s": 0.0,
            "action_min_delay_s": 0.0,
            "action_max_delay_s": 0.0,
            "idle_window_s": 0.01,
        }
    )
    jobs = make_jobs(["23710207"], carrier_code="NGT0-BTM", bill_to=0)
    result = await carrier.track_batch(MockProvider(session), jobs)

    assert result.outcomes["23710207"] == "found"
    assert result.received["23710207"] == FIXTURE
    assert ('tr:has-text("23710207") a[href*="/shipment/"]', False) in session.clicked_selectors

    parsed = carrier.parse_response(result.received["23710207"], jobs[0])
    assert parsed.reference == "23710207"
    assert parsed.carrier_code == "NGT"
    assert parsed.status == "IN_TRANSIT"
    assert parsed.raw_status == "Out for Pickup"
    assert parsed.origin == "East Windsor, NJ"
    assert parsed.destination == "HAWTHORNE, NY"
    assert parsed.service_level == "DIRECT_DELIVERY"
    assert len(parsed.events) == 5

    now = datetime(2026, 12, 8, 14, 0, 0, tzinfo=timezone.utc)
    ctx = ActivityContext(
        outcome="found",
        ml_start=now,
        ml_end=now,
        ml_status=backend_ml_status("ok"),
        ml_log="ok",
    )
    wire = carrier.build_activity_payload(jobs[0], parsed, ctx).to_wire_dict()
    assert wire["proNumber"] == "23710207"
    assert wire["carrierCode"] == "NGT0-BTM"
    assert wire["mlStatus"] == 3
    assert wire["podDateTime"] is None
    assert len(wire["events"]) == 5
    assert wire["events"][0]["city"] == "East Windsor"


@pytest.mark.asyncio
async def test_ngt_records_not_found_when_no_matching_row(tmp_path):
    session = NgtMockSession(
        not_found=True,
        eval_results={"no results": True},
    )
    carrier = NgtCarrier(debug_dir=str(tmp_path))
    carrier.definition = NGT_CONFIG.model_copy(
        update={
            "landing_settle_s": 0.0,
            "pre_submit_delay_s": 0.0,
            "action_min_delay_s": 0.0,
            "action_max_delay_s": 0.0,
            "response_timeout_s": 0.5,
        }
    )
    jobs = make_jobs(["99999999"], carrier_code="NGT0-BTM", bill_to=0)
    result = await carrier.track_batch(MockProvider(session), jobs)

    assert result.outcomes["99999999"] == "not_found"
    assert result.errors == []


def test_ngt_delivered_shipment_mapping():
    delivered_raw = {
        "data": {
            "shipment": {
                "referenceNumber": "23700001",
                "status": {"code": "DEL", "name": "Delivered"},
                "designationType": "DELIVERY",
                "podName": "J. DOE",
                "organization": {"name": "NGT-EWR", "timezone": "America/New_York"},
                "originService": {"contact": {"address": {"city": "Newark", "state": "NJ"}}},
                "destinationService": {"contact": {"address": {"city": "Boston", "state": "MA", "latitude": 42.36, "longitude": -71.05}}},
                "milestoneEvents": [
                    {"name": "DELIVERED", "timestamp": "2026-12-08T15:30:00Z", "timezone": "UTC"},
                ],
                "statusHistory": [
                    {"code": "DEL", "name": "Delivered", "updatedAt": "2026-12-08T15:30:00Z"},
                ],
            }
        }
    }
    cfg = make_carrier_config(carrier_code="NGT0-BTM", bill_to=0).model_copy(
        update={"user_name": "u@test.com", "password": SecretStr("p")}
    )
    job = TrackingJob(
        carrier=cfg,
        shipment=ShipmentRef(housebill="HB1", proNumber="23700001", vendorId="NGT0-BTM"),
        search_by="proNumber",
        search_value="23700001",
    )
    carrier = NgtCarrier(runtime_config=cfg)
    parsed = carrier.parse_response(delivered_raw, job)
    assert parsed.delivered is True
    assert parsed.status == "DELIVERED"
    assert parsed.pod_name == "J. DOE"
    assert parsed.pod_datetime == "2026-12-08T15:30:00"
