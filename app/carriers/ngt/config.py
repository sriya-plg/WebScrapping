"""Typed configuration for NGT (Cuda Cartage TMS)."""
from __future__ import annotations

from app.browser.base import BrowserConfig
from app.carriers.base import CarrierDefinition, CarrierLimits
from app.carriers.shared.login import LoginConfig


class NgtConfig(CarrierDefinition):
    input_selector: str = 'input[placeholder*="Search by Ref" i]'
    input_selector_fallbacks: tuple[str, ...] = ('input[placeholder*="Search" i]',)
    submit_selector: str = 'a[href*="/shipment/"]'
    row_link_template: str = 'tr:has-text("{pro}") a[href*="/shipment/"]'
    back_selector: str = 'button:has-text("Back"), a[href="/tracking"]'
    response_url_pattern: str = r"(?i)api\.cudacartagetms\.com/graphql"
    not_found_markers: tuple[str, ...] = (
        "No results. Try adjusting your search.",
        "No results.",
    )
    status_map: dict[str, str] = {
        "PEN": "BOOKED",
        "Pending": "BOOKED",
        "ALR": "BOOKED",
        "Alerted": "BOOKED",
        "DPU": "IN_TRANSIT",
        "Out for Pickup": "IN_TRANSIT",
        "PUP": "PICKED_UP",
        "Shipment Picked Up": "PICKED_UP",
        "OHD": "IN_TRANSIT",
        "On-Hand At Dock": "IN_TRANSIT",
        "OFD": "OUT_FOR_DELIVERY",
        "Out for Delivery": "OUT_FOR_DELIVERY",
        "DEL": "DELIVERED",
        "Delivered": "DELIVERED",
        "EXC": "EXCEPTION",
        "Exception": "EXCEPTION",
        "CAN": "EXCEPTION",
        "Cancelled": "EXCEPTION",
    }


NGT_CONFIG = NgtConfig(
    code="NGT",
    name="NGT (Cuda Cartage TMS)",
    aliases=("NGT0", "NGT0-BTM", "NGT2", "NGTLH"),
    browser=BrowserConfig(engine="playwright_stealth", headless=False, channel="chrome"),
    limits=CarrierLimits(retries=2, max_concurrency=1, min_delay_s=2.0, max_delay_s=5.0),
    batch_size=1,
    landing_settle_s=1.5,
    action_min_delay_s=0.3,
    action_max_delay_s=0.8,
    pre_submit_delay_s=0.5,
    response_timeout_s=30.0,
    idle_window_s=5.0,
    login=LoginConfig(
        username_selector="#email",
        password_selector="#password",
        submit_selector='button[type="submit"]',
        success_selector='input[placeholder*="Search by Ref" i]',
        timeout_s=25.0,
    ),
    return_to_tracking_after_submit=False,
    retry_missing_individually=False,
)
