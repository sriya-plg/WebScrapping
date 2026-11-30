"""Typed configuration for Estes Express Lines."""
from __future__ import annotations

from app.browser.base import BrowserConfig
from app.carriers.base import CarrierDefinition, CarrierLimits


class EstesConfig(CarrierDefinition):
    input_selector: str = "textarea:visible"
    input_selector_fallbacks: tuple[str, ...] = (
        'textarea[placeholder*="tracking numbers" i]',
        "#trackingNumbers",
    )
    submit_selector: str = 'button:has-text("SEARCH")'
    response_url_pattern: str = (
        r"(?i)(myestes-api\.estes-express\.com/shipmenttracking/history"
        r"|cloudapi\.estes-express\.com/v1/shipments"
        r"|shipments/history)"
    )
    pro_input_digits: int = 10
    not_found_codes: tuple[int, ...] = (50010,)
    not_found_markers: tuple[str, ...] = ("Not found or tracking information unavailable",)
    status_map: dict[str, str] = {
        "Delivered": "DELIVERED",
        "Delivery Completed - OK": "DELIVERED",
        "Out for Delivery": "OUT_FOR_DELIVERY",
        "In Transit": "IN_TRANSIT",
        "Picked Up": "PICKED_UP",
    }


ESTES_CONFIG = EstesConfig(
    code="ESTES",
    name="Estes Express Lines",
    aliases=("EXLA", "ESTE03"),
    browser=BrowserConfig(engine="playwright_stealth", headless=False),
    limits=CarrierLimits(retries=3, max_concurrency=1, min_delay_s=4.0, max_delay_s=11.0),
    batch_size=20,
    landing_settle_s=3.0,
    action_min_delay_s=0.5,
    action_max_delay_s=1.2,
    pre_submit_delay_s=3.0,
    inter_batch_delay_s=2.0,
    response_timeout_s=25.0,
    idle_window_s=2.0,
    consent_selectors=("#onetrust-accept-btn-handler", "button:has-text('Accept')"),
    return_to_tracking_after_submit=True,
    retry_missing_individually=True,
)
