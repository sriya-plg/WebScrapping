"""Unit tests for the self-contained Saia carrier package (scraping, reCAPTCHA, mapping)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

from app.browser.base import BrowserSession, CapturedResponse
from app.carriers.saia import SAIA_CONFIG, SaiaCarrier, build_saia_activity, parse_saia_response
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.tms.payload import ActivityContext
from tests.carriers.conftest import MockProvider, MockSession, make_jobs

FIXTURES = Path(__file__).parent / "fixtures"
FULL = json.loads((FIXTURES / "saia_find_full_details.json").read_text())
SUMMARY = json.loads((FIXTURES / "saia_sample.json").read_text())
START = datetime(2026, 10, 11, 7, 22, 20, tzinfo=timezone.utc)
END = datetime(2026, 10, 11, 7, 22, 25, tzinfo=timezone.utc)


def _fast_saia(
    tmp_path,
    *,
    headless: bool = True,
    typing_delay_ms: float = 0.0,
    inter_pro_delay_s: float = 0.0,
    challenge_wait_s: float = 2.0,
    detail_response_pattern: str = SAIA_CONFIG.detail_response_pattern,
) -> SaiaCarrier:
    carrier = SaiaCarrier(debug_dir=str(tmp_path))
    carrier.definition = SAIA_CONFIG.model_copy(
        update={
            "browser": SAIA_CONFIG.browser.model_copy(update={"headless": headless}),
            "landing_settle_s": 0.0,
            "pre_submit_delay_s": 0.0,
            "inter_batch_delay_s": 0.0,
            "action_min_delay_s": 0.0,
            "action_max_delay_s": 0.0,
            "idle_window_s": 0.01,
            "typing_delay_ms": typing_delay_ms,
            "inter_pro_delay_s": inter_pro_delay_s,
            "challenge_wait_s": challenge_wait_s,
            "detail_response_pattern": detail_response_pattern,
            "detail_settle_s": 0.01,
            "detail_back_settle_s": 0.0,
            "return_to_tracking_after_submit": False,
        }
    )
    return carrier


def _saia_job(housebill: str = "HB123", pro: str = "771043317403") -> TrackingJob:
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


def _ctx() -> ActivityContext:
    return ActivityContext(outcome="found", ml_start=START, ml_end=END, ml_status=3, ml_log="ok")


def test_saia_root_array_maps_11_digit_pros_and_marks_unmatched_not_found(tmp_path):
    pros = ["771043317403", "771045181604"]
    payload = [{"referenceNumbers": {"proNumber": "771043317403"}, "shipment": {"status": "In Transit"}}]
    entered = "\n".join(["77104331740", "77104518160"])
    session = MockSession({
        entered: [CapturedResponse("https://www.saia.com/api/v1/tracking/find-by-pro-number", 200, payload)]
    })
    carrier = _fast_saia(tmp_path, detail_response_pattern="")
    result = asyncio.run(carrier.track_batch(MockProvider(session), make_jobs(pros, carrier_code="SAI001")))

    assert result.missing == []
    assert result.outcomes["771043317403"] == "found"
    assert result.outcomes["771045181604"] == "not_found"
    assert result.received["771043317403"]["shipment"]["status"] == "In Transit"


def test_saia_full_details_overwrites_summary_without_wiping_siblings(tmp_path):
    summary = [
        {"referenceNumbers": {"proNumber": "771043317403"}, "shipment": {"status": "In Transit"}},
        {"referenceNumbers": {"proNumber": "771045181604"}, "shipment": {"status": "In Transit"}},
    ]
    details = {
        "referenceNumbers": {"proNumber": "771043317403"},
        "shipment": {"status": "Delivered"},
        "history": [{"date": "2026-10-11T14:30:00", "description": "Delivered", "status": "Delivered"}],
    }
    entered = "\n".join(["77104331740", "77104518160"])
    session = MockSession({
        entered: [
            CapturedResponse("https://www.saia.com/api/v1/tracking/find-by-pro-number", 200, summary),
            CapturedResponse("https://www.saia.com/api/v1/tracking/find-full-details", 200, details),
        ]
    })
    carrier = _fast_saia(tmp_path)
    result = asyncio.run(
        carrier.track_batch(
            MockProvider(session),
            make_jobs(["771043317403", "771045181604"], carrier_code="SAI001"),
        )
    )
    assert result.missing == []
    assert result.received["771043317403"]["shipment"]["status"] == "Delivered"
    assert result.received["771043317403"]["history"]
    assert result.received["771045181604"]["shipment"]["status"] == "In Transit"
    assert result.outcomes["771045181604"] == "found"


def test_saia_empty_array_records_not_found(tmp_path):
    session = MockSession({
        "77104331740": [CapturedResponse("https://www.saia.com/api/v1/tracking/find-by-pro-number", 200, [])]
    })
    carrier = _fast_saia(tmp_path)
    result = asyncio.run(
        carrier.track_batch(MockProvider(session), make_jobs(["771043317403"], carrier_code="SAI001"))
    )
    assert result.missing == []
    assert result.received["771043317403"] == []
    assert result.outcomes["771043317403"] == "not_found"


def test_saia_collect_full_details_clicks_row_and_captures_details(tmp_path):
    pro = "77137570910"
    summary = [{"referenceNumbers": {"proNumber": pro}, "shipment": {"status": "In Transit"}}]
    pro_rx = r"\\D*".join(pro)
    click_selector = f':text-matches("{pro_rx}") >> nth=0'
    session = MockSession(
        {pro: [CapturedResponse("https://www.saia.com/api/v1/tracking/find-by-pro-number", 200, summary)]},
        detail_responses_by_selector={
            click_selector: [CapturedResponse("https://www.saia.com/api/v1/tracking/find-full-details", 200, FULL)]
        },
    )
    carrier = _fast_saia(tmp_path)
    result = asyncio.run(carrier.track_batch(MockProvider(session), make_jobs([pro], carrier_code="SAI001")))

    assert result.missing == []
    assert result.received[pro]["shipmentInformation"]["status"] == "Delivered"
    assert len(result.received[pro]["history"]) == 3


def test_saia_gradual_typing_enters_chunks_with_delays(tmp_path):
    pros = ["771043317403", "771045181604"]
    entered = "77104331740\n77104518160"
    payload = [
        {"proNumber": "77104331740", "status": "In Transit"},
        {"proNumber": "77104518160", "status": "Delivered"},
    ]
    session = MockSession({
        entered: [CapturedResponse("https://www.saia.com/api/v1/tracking/find-by-pro-number", 200, payload)]
    })
    carrier = _fast_saia(tmp_path, typing_delay_ms=75, inter_pro_delay_s=0.01, detail_response_pattern="")
    result = asyncio.run(carrier.track_batch(MockProvider(session), make_jobs(pros, carrier_code="SAI001")))

    assert result.missing == []
    assert len(session.typed_chunks) >= 3
    assert any(chunk[1] == 75 for chunk in session.typed_chunks)


def test_saia_summary_and_full_details_mapping():
    summary_result = parse_saia_response(SUMMARY[0], _saia_job("HB123", "771043317403"))
    assert summary_result.status == "IN_TRANSIT"
    assert summary_result.reference == "771043317403"
    assert summary_result.events == []

    job = _saia_job("HB123", "77137570910")
    full_result = parse_saia_response(FULL, job)
    assert full_result.status == "DELIVERED" and full_result.delivered
    assert full_result.service_level == "PPD"
    assert full_result.pod_name == "Received by-Shawn"
    assert full_result.pod_datetime.startswith("2026-09-15T12:13")
    assert full_result.origin == "CALIX"
    assert full_result.destination == "ALLO COMMUNICATIONS"
    assert len(full_result.events) == 3
    assert full_result.events[0].code == "Delivered"
    assert full_result.events[0].location == "YUMA, AZ"
    assert full_result.events[0].timestamp == "2026-09-15T12:13:00"

    payload = build_saia_activity(job, full_result, _ctx()).to_wire_dict()
    assert payload["housebill"] == "HB123"
    assert payload["proNumber"] == "77137570910"
    assert payload["carrierCode"] == "SAI001"
    assert payload["billTo"] == 134034
    assert payload["serviceLevel"] == "PPD"
    assert payload["podName"] == "Received by-Shawn"
    assert payload["podDateTime"] == "2026-09-15T12:13:00Z"
    assert payload["mlStatus"] == 3
    assert payload["mlStartDateTime"] == "2026-10-11T07:22:20Z"
    ev = payload["events"][0]
    assert ev["code"] == "Delivered"
    assert ev["eventDateTime"] == "2026-09-15T12:13:00Z"
    assert "timezone" not in ev
    assert ev["city"] == "YUMA"
    assert ev["state"] == "AZ"
    assert ev["lat"] == 0
    assert ev["long"] == 0


class CaptchaMockSession(BrowserSession):
    def __init__(self, *, bframe_visible: bool = False, solve_after_ticks: int | None = None, responses=None):
        self.bframe_visible = bframe_visible
        self.solve_after_ticks = solve_after_ticks
        self.responses = responses or {}
        self.ticks = 0
        self.verified = False
        self.state_saved = False
        self.input_value = ""
        self.page = None

    async def goto(self, url): pass
    async def fill(self, selector, value, human=True, frame=None): self.input_value = value
    async def set_input_value(self, selector, value, frame=None): self.input_value = value
    async def type_text(self, selector, text, delay_ms=0, clear=False, frame=None): self.input_value = text
    async def get_value(self, selector, frame=None): return self.input_value
    async def click(self, selector, frame=None, force=False): pass
    async def press(self, selector, key, frame=None): pass
    async def select_option(self, selector, value, frame=None): pass
    async def wait_for_selector(self, selector, timeout_s=20, frame=None): return True

    async def is_visible(self, selector, frame=None):
        if selector == "#recaptcha-anchor":
            return True
        if selector == "#recaptcha-anchor[aria-checked='true']":
            return self.verified
        return False

    async def evaluate(self, expression, arg=None):
        self.ticks += 1
        if self.solve_after_ticks is not None and self.ticks >= self.solve_after_ticks:
            self.verified = True
            if "g-recaptcha-response" in expression:
                return "mock_captcha_token_12345"
        if "recaptcha/api2/bframe" in expression:
            return self.bframe_visible and not self.verified
        if "g-recaptcha-response" in expression:
            return "mock_captcha_token_12345" if self.verified else ""
        return None

    async def discover_search_box(self): return None

    async def capture_all(self, action, timeout_s=30, settle_s=1, until=None):
        await action()
        return self.responses.get(self.input_value, [])

    async def looks_blocked(self, markers=None): return False
    async def save_debug(self, path): return path
    def current_url(self): return "https://www.saia.com/track"
    async def save_state(self): self.state_saved = True
    async def close(self): pass


def test_saia_captcha_headless_aborts_without_not_found(tmp_path):
    session = CaptchaMockSession(bframe_visible=True, solve_after_ticks=None)
    carrier = _fast_saia(tmp_path, headless=True)
    jobs = make_jobs(["771375800603", "771375709105"], carrier_code="SAI001")

    result = asyncio.run(carrier.track_batch(MockProvider(session), jobs))
    assert result.outcomes["771375800603"] == "error"
    assert result.outcomes["771375709105"] == "error"
    assert "not_found" not in result.outcomes.values()
    assert result.error_type == "ChallengeError"
    assert result.failed_step in ("click submit", "recaptcha_challenge")


def test_saia_captcha_human_assisted_resumption(tmp_path):
    pro = "771375800603"
    entered = "77137580060"
    payload = [{"proNumber": "77137580060", "status": "Delivered"}]
    responses = {
        entered: [CapturedResponse("https://www.saia.com/api/v1/tracking/find-by-pro-number", 200, payload)]
    }
    session = CaptchaMockSession(bframe_visible=True, solve_after_ticks=2, responses=responses)
    carrier = _fast_saia(tmp_path, headless=False, challenge_wait_s=2.0, detail_response_pattern="")

    result = asyncio.run(carrier.track_batch(MockProvider(session), make_jobs([pro], carrier_code="SAI001")))
    assert result.missing == []
    assert pro in result.received
    assert result.outcomes[pro] == "found"
    assert session.state_saved is True


def test_saia_captcha_human_assisted_timeout(tmp_path):
    session = CaptchaMockSession(bframe_visible=True, solve_after_ticks=999)
    carrier = _fast_saia(tmp_path, headless=False, challenge_wait_s=0.6)

    result = asyncio.run(
        carrier.track_batch(MockProvider(session), make_jobs(["771375800603"], carrier_code="SAI001"))
    )
    assert result.error_type == "ChallengeError"
    assert "timed out waiting for human intervention" in result.error_message
    assert result.outcomes["771375800603"] == "error"
