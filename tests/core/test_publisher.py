"""Tests for Pydantic TMS payload invariants and batch publisher."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from app.backend.client import ActivityPostResult
from app.carriers.saia import SaiaCarrier
from app.core.publisher import publish_batch
from app.models import CarrierConfig, ScrapeBatchResult, ShipmentRef, TrackingJob, TrackingResult
from app.tms.payload import (
    ActivityContext,
    backend_datetime,
    backend_ml_status,
    build_activity_payload,
)


def _job(housebill: str, pro: str) -> TrackingJob:
    config = CarrierConfig(
        id=1,
        carrierName="Saia",
        carrierCode="SAI001",
        trackingUrl="https://www.saia.com/track",
        billTo=134034,
        customerName="Calix",
        isActive=True,
    )
    return TrackingJob(
        carrier=config,
        shipment=ShipmentRef(housebill=housebill, proNumber=pro, vendorId="SAI001"),
        search_by="proNumber",
        search_value=pro,
    )


def test_event_code_capped_at_50_chars_and_bill_to_protected():
    job = _job("HB123", "184-8684463")
    long_status = "En route to delivery facility at Marshall, MI (095)"
    assert len(long_status) > 50

    result = TrackingResult(
        reference="1848684463",
        ref_type="PRO",
        carrier_code="WRONG_CARRIER",
        bill_to="WRONG_BILL_TO",
        status="DELIVERED",
        events=[{"timestamp": "2026-10-07T13:01:59-05:00", "description": "Actual Delivery", "status": long_status}],
    )
    start = datetime(2026, 10, 11, 7, 22, 20, tzinfo=timezone.utc)
    ctx = ActivityContext(outcome="found", ml_start=start, ml_end=start, ml_status=3, ml_log="ok")
    payload = build_activity_payload(job, result, ctx).to_wire_dict()

    assert payload["billTo"] == 134034
    assert payload["carrierCode"] == "SAI001"
    assert len(payload["events"][0]["code"]) == 50
    assert payload["events"][0]["code"] == long_status[:50]


def test_backend_datetime_and_ml_status_mapping():
    assert backend_datetime("2026-10-11T07:22:20.874Z") == "2026-10-11T07:22:20Z"
    assert backend_datetime(datetime(2026, 10, 11, 7, 22, 20, tzinfo=timezone.utc)) == "2026-10-11T07:22:20Z"

    assert backend_ml_status("ok") == 3
    assert backend_ml_status("not_found") == 4
    assert backend_ml_status("no_response") == 4
    assert backend_ml_status("map_failed") == 4
    assert backend_ml_status("error") == 4
    assert backend_ml_status("unexpected") == 4


class RecordingBackend:
    def __init__(self, *, reject: bool = False):
        self.payloads: list[dict] = []
        self.reject = reject

    async def add_carrier_activity(self, payload):
        self.payloads.append(payload)
        if self.reject:
            return ActivityPostResult(ok=False, status_code=200, body={"isSuccess": False}, error_message="rejected")
        return ActivityPostResult(ok=True, status_code=200, body={"isSuccess": True})


def test_publish_batch_posts_one_per_housebill_and_logs(caplog):
    jobs = [_job("H1", "p1"), _job("H2", "p2")]
    outcome = ScrapeBatchResult(
        requested=["p1", "p2"],
        received={"p1": {"referenceNumbers": {"proNumber": "p1"}, "shipment": {"status": "In Transit"}}},
        outcomes={"p1": "found"},
        summaries={"p1": {}},
        missing=["p2"],
    )
    backend = RecordingBackend()
    carrier = SaiaCarrier(runtime_config=jobs[0].carrier)

    class Settings:
        dry_run = False
        post_errors_to_tms = False

    with caplog.at_level("INFO"):
        stats = asyncio.run(publish_batch(Settings(), backend, carrier, jobs, "run1", outcome))

    assert stats["posted"] == 2
    by_hb = {p["housebill"]: p for p in backend.payloads}
    assert by_hb["H1"]["mlStatus"] == 3
    assert by_hb["H2"]["mlStatus"] == 4
    assert "missing" in by_hb["H2"]["mlLog"]
    assert "[SCRAPE] carrier=SAIA housebill=H1 pro=p1 outcome=FOUND" in caplog.text
    assert "scraped_content:" in caplog.text
    assert "[TMS] carrier=SAIA housebill=H1 pro=p1 post=SUCCESS http_status=200" in caplog.text
    assert "[SCRAPE] carrier=SAIA housebill=H2 pro=p2 outcome=ERROR" in caplog.text
    assert caplog.text.count("tms_payload:") == 2


def test_publish_batch_skips_or_posts_errors_and_handles_rejection(caplog):
    jobs = [_job("HB1", "PRO1")]
    outcome = ScrapeBatchResult(
        requested=["PRO1"],
        received={},
        outcomes={"PRO1": "error"},
        summaries={"PRO1": {"error_type": "RuntimeError", "error_message": "Browser launch failed", "failed_step": "launch browser"}},
        missing=["PRO1"],
        failed_step="launch browser",
        error_type="RuntimeError",
        error_message="Browser launch failed",
        first_error="RuntimeError@launch browser",
    )
    carrier = SaiaCarrier(runtime_config=jobs[0].carrier)

    class SkipErrSettings:
        dry_run = False
        post_errors_to_tms = False

    backend_skip = RecordingBackend()
    with caplog.at_level("WARNING"):
        stats = asyncio.run(publish_batch(SkipErrSettings(), backend_skip, carrier, jobs, "r1", outcome))
    assert stats == {"posted": 0, "skipped": 1, "failed": 0}
    assert backend_skip.payloads == []

    class PostErrSettings:
        dry_run = False
        post_errors_to_tms = True

    backend_post = RecordingBackend()
    stats_post = asyncio.run(publish_batch(PostErrSettings(), backend_post, carrier, jobs, "r2", outcome))
    assert stats_post["posted"] == 1
    assert backend_post.payloads[0]["mlStatus"] == 4
    assert "RuntimeError: Browser launch failed @launch browser" in backend_post.payloads[0]["mlError"]

    backend_reject = RecordingBackend(reject=True)
    stats_rej = asyncio.run(publish_batch(PostErrSettings(), backend_reject, carrier, jobs, "r3", outcome))
    assert stats_rej["posted"] == 0
    assert stats_rej["failed"] == 1


def test_shared_bill_to_resolver_handles_bill_to_zero_and_mixed_shipments():
    from app.carriers.fedex.mapper import build_fedex_activity, parse_fedex_response
    from app.carriers.shared import resolve_job_bill_to

    fedex_cfg = CarrierConfig(
        id=10,
        carrierName="FedEx",
        carrierCode="FEDEX",
        trackingUrl="https://www.fedex.com/en-us/home.html",
        billTo=0,
        customerName=None,
        isActive=True,
    )
    ship_a = ShipmentRef.model_validate(
        {"billTo": 134034, "housebill": 23674684, "proNumber": "877262067989", "carrierCode": "FEDEX"}
    )
    ship_b = ShipmentRef.model_validate(
        {"billTo": 998877, "housebill": 23674685, "proNumber": "877262067990", "carrierCode": "FEDEX"}
    )
    ship_none = ShipmentRef.model_validate(
        {"housebill": 23674686, "proNumber": "877262067991", "carrierCode": "SAI001"}
    )

    job_a = TrackingJob(carrier=fedex_cfg, shipment=ship_a, search_by="proNumber", search_value="877262067989")
    job_b = TrackingJob(carrier=fedex_cfg, shipment=ship_b, search_by="proNumber", search_value="877262067990")
    job_fallback = TrackingJob(carrier=_job("H1", "p1").carrier, shipment=ship_none, search_by="proNumber", search_value="p1")

    assert resolve_job_bill_to(job_a) == 134034
    assert resolve_job_bill_to(job_b) == 998877
    assert resolve_job_bill_to(job_fallback) == 134034

    start = datetime(2026, 12, 8, 17, 0, 0, tzinfo=timezone.utc)
    ctx = ActivityContext(outcome="found", ml_start=start, ml_end=start, ml_status=3, ml_log="ok")

    res_a = parse_fedex_response({"output": {"packages": [{"trackingNbr": "877262067989", "keyStatus": "Delivered", "delivered": True}]}}, job_a)
    res_b = parse_fedex_response({"output": {"packages": [{"trackingNbr": "877262067990", "keyStatus": "In Transit", "inTransit": True}]}}, job_b)
    assert res_a.bill_to == "134034"
    assert res_b.bill_to == "998877"

    payload_a = build_fedex_activity(job_a, res_a, ctx).to_wire_dict()
    payload_b = build_fedex_activity(job_b, res_b, ctx).to_wire_dict()
    assert payload_a["billTo"] == 134034
    assert payload_b["billTo"] == 998877

    # Also works identically for any other carrier (e.g. SAIA) configured with billTo=0.
    saia_zero_cfg = _job("H3", "33333333333").carrier.model_copy(update={"bill_to": 0})
    saia_job = TrackingJob(carrier=saia_zero_cfg, shipment=ship_a, search_by="proNumber", search_value="877262067989")
    saia_payload = build_activity_payload(saia_job, None, ctx).to_wire_dict()
    assert saia_payload["billTo"] == 134034
