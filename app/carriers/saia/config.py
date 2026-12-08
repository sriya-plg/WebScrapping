"""Typed configuration for Saia LTL Freight."""
from __future__ import annotations

from app.browser.base import BrowserConfig
from app.carriers.base import CarrierDefinition, CarrierLimits


class SaiaConfig(CarrierDefinition):
    input_selector: str = "#trackingNumbers"
    submit_selector: str = 'button[aria-label="Track your shipment now"]'
    response_url_pattern: str = r"(?i)/api/v1/tracking/(find-full-details?|find-by-pro-number)"
    detail_response_pattern: str = r"(?i)/api/v1/tracking/find-full-details"
    detail_click_selector: str = ':text-matches("{pro_rx}") >> nth=0'
    detail_back_selector: str | None = None
    detail_timeout_s: float = 20.0
    detail_settle_s: float = 1.5
    detail_back_settle_s: float = 1.0
    pro_input_digits: int = 11
    typing_delay_ms: float = 250.0
    status_map: dict[str, str] = {
        "Delivered": "DELIVERED",
        "Delivery Completed - OK": "DELIVERED",
        "Delivery Completed": "DELIVERED",
        "In Transit": "IN_TRANSIT",
        "Out for Delivery": "OUT_FOR_DELIVERY",
        "Picked Up": "PICKED_UP",
    }


SAIA_CONFIG = SaiaConfig(
    code="SAIA",
    name="Saia LTL Freight",
    aliases=("SAIA_LTL", "SAI001"),
    browser=BrowserConfig(engine="playwright_stealth", headless=False, channel="chrome"),
    limits=CarrierLimits(
        retries=2,
        max_concurrency=1,
        min_delay_s=8.0,
        max_delay_s=20.0,
        breaker_threshold=3,
        breaker_cooldown_s=3600,
    ),
    block_markers=("just a moment", "verify you are human", "attention required"),
    batch_size=30,
    landing_settle_s=2.5,
    action_min_delay_s=1.0,
    action_max_delay_s=2.5,
    pre_submit_delay_s=2.5,
    inter_pro_delay_s=1.0,
    inter_batch_delay_s=4.0,
    response_timeout_s=45.0,
    idle_window_s=2.0,
    challenge_wait_s=60.0,
    consent_selectors=("#close-pc-btn-handler", 'button:has-text("Confirm My Choices")'),
    return_to_tracking_after_submit=True,
    retry_missing_individually=False,
)
