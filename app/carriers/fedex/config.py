"""Typed configuration for FedEx."""
from __future__ import annotations

from app.browser.base import BrowserConfig
from app.carriers.base import CarrierDefinition, CarrierLimits


class FedExConfig(CarrierDefinition):
    input_selector: str = (
        '#PageTrackingModule-large input[name="trackingNumber"]:visible, '
        "form.homepage-b-links__track input.fxp-c-form__input:visible"
    )
    input_selector_fallbacks: tuple[str, ...] = (
        "form.homepage-b-links__track input.fxp-c-form__input:visible",
        '#PageTrackingModule-large input[name="trackingNumber"]',
        'input#trackingModuleTrackingNum[placeholder="TRACKING ID"]:visible',
        'input[placeholder="Tracking number"]:visible',
        "#trackingModuleTrackingNum:visible",
        'input[name="trackingNumber"]:visible',
    )
    submit_selector: str = (
        '#PageTrackingModule-large button[type="submit"]:visible, '
        "form.homepage-b-links__track button.fxp-c-form__button:visible"
    )
    submit_selector_fallbacks: tuple[str, ...] = (
        "form.homepage-b-links__track button.fxp-c-form__button:visible",
        '#PageTrackingModule-large button[type="submit"]',
        'button[aria-label="Track"]:visible',
        'button[aria-label="Click here to track your package"]:visible',
        "button.cc-aem-c-button--primary:visible",
    )
    response_url_pattern: str = r"(?i)api\.fedex\.com/track/v\d+/shipments\b"
    not_found_markers: tuple[str, ...] = (
        "no record of this tracking number",
        "tracking number cannot be found",
        "cannot locate any details",
        "this tracking number cannot be found",
    )
    status_map: dict[str, str] = {
        "DL": "DELIVERED",
        "Delivered": "DELIVERED",
        "OD": "OUT_FOR_DELIVERY",
        "On FedEx vehicle for delivery": "OUT_FOR_DELIVERY",
        "Out for Delivery": "OUT_FOR_DELIVERY",
        "IT": "IN_TRANSIT",
        "AR": "IN_TRANSIT",
        "DP": "IN_TRANSIT",
        "HP": "IN_TRANSIT",
        "On the way": "IN_TRANSIT",
        "In Transit": "IN_TRANSIT",
        "Arrived at FedEx location": "IN_TRANSIT",
        "Departed FedEx location": "IN_TRANSIT",
        "Left FedEx origin facility": "IN_TRANSIT",
        "At local FedEx facility": "IN_TRANSIT",
        "Ready for recipient pickup": "IN_TRANSIT",
        "PU": "PICKED_UP",
        "IP": "PICKED_UP",
        "DO": "PICKED_UP",
        "Picked up": "PICKED_UP",
        "In FedEx possession": "PICKED_UP",
        "Dropped off at FedEx OnSite": "PICKED_UP",
        "OC": "BOOKED",
        "Shipment information sent to FedEx": "BOOKED",
        "DE": "EXCEPTION",
        "SE": "EXCEPTION",
        "CA": "EXCEPTION",
        "CD": "EXCEPTION",
        "HL": "EXCEPTION",
        "Delivery exception": "EXCEPTION",
        "Clearance delay": "EXCEPTION",
    }


FEDEX_CONFIG = FedExConfig(
    code="FEDEX",
    name="FedEx",
    aliases=(),
    browser=BrowserConfig(engine="playwright_stealth", headless=False, channel="chrome"),
    limits=CarrierLimits(
        retries=2,
        max_concurrency=1,
        min_delay_s=4.0,
        max_delay_s=11.0,
        breaker_threshold=3,
        breaker_cooldown_s=1800,
    ),
    block_markers=(
        "just a moment",
        "verify you are human",
        "attention required",
        "access denied",
        "unusual traffic",
        "don't have permission to view this webpage",
        "incident number",
    ),
    batch_size=1,
    landing_settle_s=2.5,
    action_min_delay_s=0.5,
    action_max_delay_s=1.2,
    pre_submit_delay_s=0.6,
    response_timeout_s=45.0,
    idle_window_s=4.0,
    consent_selectors=(
        "dialog.fxg-u-modal a.js-modal-close",
        'button:has-text("Accept All Cookies")',
        'button:has-text("ACCEPT ALL COOKIES")',
        'button:has-text("Reject All")',
        ".callout .closebtn",
        "#fedexmodal button.close",
        "#desktopModal button.close",
    ),
    return_to_tracking_after_submit=True,
    retry_missing_individually=False,
)
