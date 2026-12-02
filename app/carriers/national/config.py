"""Typed configuration for National Delivery Systems."""
from __future__ import annotations

from app.browser.base import BrowserConfig
from app.carriers.base import CarrierDefinition, CarrierLimits


class NationalConfig(CarrierDefinition):
    input_selector: str = 'form[name="frmExternalTrace"] tr:first-child input[name="search_value[]"]'
    input_selector_fallbacks: tuple[str, ...] = (
        'form[name="frmExternalTrace"] input[name="search_value[]"]',
    )
    submit_selector: str = 'form[name="frmExternalTrace"] input[name="Submit"][value="Track"]'
    submit_selector_fallbacks: tuple[str, ...] = (
        'form[name="frmExternalTrace"] input[name="Submit"]',
    )
    second_input_selector: str = 'form[name="frmExternalTrace"] tr:first-child input[name="search_value[]"]'
    second_submit_selector: str = 'form[name="frmExternalTrace"] input[name="Submit"][value="Submit"]'
    second_submit_selector_fallbacks: tuple[str, ...] = (
        'form[name="frmExternalTrace"] input[name="Submit"]',
    )
    external_trace_page_pattern: str = r"(?i)ndsweb\.tmwcloud\.com/trace/external\.msw"
    bill_viewer_page_pattern: str = r"(?i)ndsweb\.tmwcloud\.com/trace/external_bill_viewer\.msw"
    external_trace_url_pattern: str = r"(?i)bill_details_ajax\.msw.*[?&]func=ExternalTrace\b"
    response_url_pattern: str = r"(?i)bill_details_ajax\.msw.*[?&]func=BillDetails\b"
    not_found_markers: tuple[str, ...] = ("No Results found",)
    status_map: dict[str, str] = {
        "DELVD": "DELIVERED",
        "DELIVERED": "DELIVERED",
        "OFDL": "OUT_FOR_DELIVERY",
        "OUT FOR DELIVERY": "OUT_FOR_DELIVERY",
        "PICKD": "PICKED_UP",
        "PICKUP": "PICKED_UP",
        "PICKED UP": "PICKED_UP",
        "PUP": "PICKED_UP",
        "DISP": "IN_TRANSIT",
        "DISPATCHED": "IN_TRANSIT",
        "INTRANSIT": "IN_TRANSIT",
        "IN TRANSIT": "IN_TRANSIT",
        "ARRIV": "IN_TRANSIT",
        "DEPRT": "IN_TRANSIT",
        "AVL": "BOOKED",
        "AVAILABLE": "BOOKED",
        "EXC": "EXCEPTION",
        "EXCP": "EXCEPTION",
    }


NATIONAL_CONFIG = NationalConfig(
    code="NATIONA",
    name="National Delivery Systems",
    aliases=(),
    browser=BrowserConfig(engine="playwright_stealth", headless=False),
    limits=CarrierLimits(retries=2, max_concurrency=1, min_delay_s=4.0, max_delay_s=11.0),
    batch_size=1,
    landing_settle_s=2.0,
    action_min_delay_s=0.4,
    action_max_delay_s=1.2,
    pre_submit_delay_s=0.5,
    response_timeout_s=30.0,
    idle_window_s=3.5,
    return_to_tracking_after_submit=True,
    retry_missing_individually=False,
)
