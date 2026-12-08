"""Typed configuration for Forward Air."""
from __future__ import annotations

from app.browser.base import BrowserConfig
from app.carriers.base import CarrierDefinition, CarrierLimits


class ForwardAirConfig(CarrierDefinition):
    input_selector: str = "#fwrd-tracking-tags"
    submit_selector: str = 'button.trk-shp-btn:has-text("Track Shipments")'
    response_url_pattern: str = r"(?i)api-prod\.forwardair\.com/tracking/shipments"
    status_map: dict[str, str] = {
        "Delivered": "DELIVERED",
        "Recovered": "DELIVERED",
        "Invoiced": "IN_TRANSIT",
        "Picked Up": "PICKED_UP",
        "Out for delivery": "OUT_FOR_DELIVERY",
        "Out for Delivery": "OUT_FOR_DELIVERY",
        "In Transit": "IN_TRANSIT",
        "Cancelled": "IN_TRANSIT",
    }


FORWARD_AIR_CONFIG = ForwardAirConfig(
    code="FORWARDAIR",
    name="Forward Air",
    aliases=("FWDA", "FORW-LTL"),
    browser=BrowserConfig(engine="playwright_stealth", headless=False, channel="chrome"),
    limits=CarrierLimits(retries=2, max_concurrency=1, min_delay_s=4.0, max_delay_s=11.0),
    batch_size=10,
    landing_settle_s=2.0,
    action_min_delay_s=0.6,
    action_max_delay_s=1.5,
    pre_submit_delay_s=0.8,
    inter_pro_delay_s=0.15,
    response_timeout_s=45.0,
    idle_window_s=2.0,
    consent_selectors=("#onetrust-reject-all-handler", "#onetrust-accept-btn-handler"),
    return_to_tracking_after_submit=True,
    retry_missing_individually=True,
)
