"""Tests for PLG HTTP backend client and shipment intake grouping."""
from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from app.backend.client import ActivityPostResult, BackendUnavailable, HttpBackend
from app.core.intake import build_jobs
from app.models import CarrierConfig, ShipmentRef
from app.settings import BackendSettings

CONFIG = {
    "id": 1,
    "carrierName": "SAIA",
    "carrierCode": "SAI001",
    "trackingUrl": "https://example.test",
    "billTo": 134034,
    "customerName": "Client",
    "processingFrequency": 0,
    "processingDelay": 0,
    "userName": "user",
    "password": "secret-password",
    "isActive": True,
    "createdBy": 1,
}


def make_mock_backend(handler, *, retry_attempts: int = 2) -> HttpBackend:
    client = HttpBackend(BackendSettings(base_url="https://backend.test", retry_attempts=retry_attempts))
    transport = httpx.MockTransport(handler)
    client.http = httpx.AsyncClient(base_url="https://backend.test", transport=transport)
    client.http_activity = httpx.AsyncClient(base_url="https://backend.test", transport=transport)
    return client


def test_add_carrier_activity_returns_typed_result_and_detects_rejection():
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        if captured["body"]["housebill"] == "REJECT":
            return httpx.Response(200, json={"isSuccess": False, "message": "duplicate"})
        return httpx.Response(200, json={"isSuccess": True, "id": 99})

    async def run():
        async with make_mock_backend(handler) as client:
            ok_res = await client.add_carrier_activity({
                "housebill": "23673123",
                "proNumber": "771377522906",
                "carrierCode": "SAI001",
                "billTo": 134034,
                "mlStatus": 3,
                "events": [],
            })
            assert isinstance(ok_res, ActivityPostResult)
            assert ok_res.ok is True
            assert ok_res.status_code == 200
            assert ok_res.body["id"] == 99

            rej_res = await client.add_carrier_activity({"housebill": "REJECT", "proNumber": "1"})
            assert rej_res.ok is False
            assert rej_res.status_code == 200
            assert "duplicate" in rej_res.error_message

    asyncio.run(run())


def test_add_carrier_activity_retries_5xx_and_does_not_retry_4xx():
    calls = {"count": 0}

    def handler(request):
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(503, json={"error": "busy"})
        return httpx.Response(200, json={"isSuccess": True})

    async def run():
        async with make_mock_backend(handler, retry_attempts=2) as client:
            res = await client.add_carrier_activity({"housebill": "H1", "proNumber": "P1"})
            assert res.ok is True
            assert calls["count"] == 2

    asyncio.run(run())

    bad_calls = {"count": 0}

    def handler_400(request):
        bad_calls["count"] += 1
        return httpx.Response(400, json={"error": "bad payload"})

    async def run_400():
        async with make_mock_backend(handler_400, retry_attempts=3) as client:
            res = await client.add_carrier_activity({"housebill": "H1", "proNumber": "P1"})
            assert res.ok is False
            assert res.status_code == 400
            assert bad_calls["count"] == 1

    asyncio.run(run_400())


def test_get_carrier_shipment_details_numeric_housebill():
    payload = [
        {"housebill": 23668423, "proNumber": "164-8491797", "carrierCode": "ESTE03", "serviceLevel": "5D", "status": "In Transit"},
        {"housebill": 23668502, "proNumber": "184-8683493", "carrierCode": "ESTE03", "serviceLevel": "5D", "status": "Delivered"},
    ]

    async def run():
        async with make_mock_backend(lambda _req: httpx.Response(200, json=payload)) as client:
            rows = await client.get_shipments(134034, "ESTE03")
            assert len(rows) == 2
            assert rows[0].housebill == "23668423"
            assert rows[0].pro_number == "164-8491797"
            assert rows[0].vendor_id == ""

    asyncio.run(run())


def test_config_and_shipments_filter_empty_and_duplicate_pro():
    def handler(request):
        if request.url.path.endswith("GetCarrierConfigurationDetails"):
            return httpx.Response(200, json=[CONFIG, {**CONFIG, "id": 2, "isActive": False}])
        assert json.loads(request.content) == {"billTo": 134034, "carrierCode": "SAI001"}
        return httpx.Response(
            200,
            json=[
                {"housebill": "h1", "proNumber": "p1", "vendorId": "SAI001"},
                {"housebill": "h2", "proNumber": "P1", "vendorId": "SAI001"},
                {"housebill": "h3", "proNumber": " ", "vendorId": "SAI001"},
            ],
        )

    async def run():
        async with make_mock_backend(handler) as client:
            configs = await client.get_carrier_configs()
            assert len([c for c in configs if c.is_active]) == 1
            assert "secret-password" not in repr(configs[0])
            jobs_by_customer = await build_jobs(client)
            jobs = jobs_by_customer["Client"]["SAI001"]
            assert [job.search_value for job in jobs] == ["p1"]

    asyncio.run(run())


def test_retries_503_then_succeeds_and_final_503_raises(caplog):
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(503 if calls < 2 else 200, json=[])

    async def run():
        async with make_mock_backend(handler, retry_attempts=2) as client:
            assert await client.get_carrier_configs() == []
            assert calls == 2
            caplog.set_level(logging.INFO)
            logging.getLogger(__name__).info("configuration fetched")
            assert "secret-password" not in caplog.text

        async with make_mock_backend(lambda _r: httpx.Response(503), retry_attempts=1) as fail_client:
            with pytest.raises(BackendUnavailable):
                await fail_client.get_carrier_configs()

    asyncio.run(run())


def test_build_jobs_isolates_carrier_failure():
    configs = [
        CarrierConfig.model_validate(CONFIG),
        CarrierConfig.model_validate({**CONFIG, "id": 2, "carrierCode": "FAIL"}),
        CarrierConfig.model_validate({**CONFIG, "id": 3, "carrierCode": "OFF", "isActive": False}),
    ]

    class FakeBackend:
        async def get_carrier_configs(self):
            return configs

        async def get_shipments(self, bill_to, code):
            if code == "FAIL":
                raise BackendUnavailable("offline")
            return [
                ShipmentRef(housebill="h1", proNumber=" p1 ", vendorId=code),
                ShipmentRef(housebill="h2", proNumber="P1", vendorId=code),
                ShipmentRef(housebill="h3", proNumber="", vendorId=code),
            ]

    grouped = asyncio.run(build_jobs(FakeBackend()))
    assert list(grouped["Client"]) == ["SAI001"]
    assert [j.search_value for j in grouped["Client"]["SAI001"]] == ["p1"]
