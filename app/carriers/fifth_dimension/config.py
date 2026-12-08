"""Typed configuration for 5th Dimension Logistix (e-Courier Customer Portal)."""
from __future__ import annotations

from app.browser.base import BrowserConfig
from app.carriers.base import CarrierDefinition, CarrierLimits


class FifthDimensionConfig(CarrierDefinition):
    """Configuration for the direct e-Courier JSON API (5th Dimension Logistix)."""

    tenant_name: str = "5dmlx"
    api_base_url_template: str = (
        "https://{tenant}.e-courier.com/{tenant}/software/xml/ecJsonCustomerPortal.asmx"
    )
    login_mode: str = "webremote"
    lookback_days: int = 180
    lookahead_days: int = 7
    page_size: int = 25
    request_timeout_s: float = 30.0
    retry_attempts: int = 3
    status_map: dict[str, str] = {
        "Delivered": "DELIVERED",
        "DELIVERED": "DELIVERED",
        "PodSign at Delivery stop": "DELIVERED",
        "Out for Delivery": "OUT_FOR_DELIVERY",
        "OUT FOR DELIVERY": "OUT_FOR_DELIVERY",
        "OFD": "OUT_FOR_DELIVERY",
        "Picked Up": "PICKED_UP",
        "PICKED UP": "PICKED_UP",
        "PodSign at Pickup stop": "PICKED_UP",
        "Dispatched": "IN_TRANSIT",
        "In Transit": "IN_TRANSIT",
        "Invoiced": "DELIVERED",
        "New": "LABEL_CREATED",
    }


FIFTH_DIMENSION_CONFIG = FifthDimensionConfig(
    code="5THD",
    name="5th Dimension Logistix",
    aliases=("FIFTHDIMENSION", "5THDIMENSION", "5DMLX", "FIFTH_DIMENSION"),
    browser=BrowserConfig(engine="playwright_stealth", headless=True),
    limits=CarrierLimits(
        retries=3,
        max_concurrency=1,
        min_delay_s=0.5,
        max_delay_s=1.5,
        breaker_threshold=3,
        breaker_cooldown_s=1800,
    ),
    batch_size=25,
    landing_settle_s=0.0,
    action_min_delay_s=0.0,
    action_max_delay_s=0.0,
    pre_submit_delay_s=0.0,
    inter_pro_delay_s=0.1,
    inter_batch_delay_s=0.0,
    response_timeout_s=30.0,
    idle_window_s=0.0,
    return_to_tracking_after_submit=False,
    retry_missing_individually=False,
)
